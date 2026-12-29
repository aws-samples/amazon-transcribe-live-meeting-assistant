# LMA Integration Tests

End-to-end tests that run against a **live deployed LMA stack** (not mocks).
They validate the runtime surfaces that unit tests and static analysis can't
reach — in particular the areas touched by the dependency-upgrade batch
(PR #400): the Fastify 5 WebSocket transcriber, the LMA API data plane,
and the Virtual Participant launch path (Zoom SDK 6).

## Prerequisites

1. A deployed LMA stack. To create a throwaway one from local code:
   ```bash
   AWS_PROFILE=default lma deploy --stack-name lma-integtest1 \
       --from-code . --admin-email you@example.com --wait
   ```
2. The LMA SDK + test deps installed in the repo venv:
   ```bash
   make setup-cli-dev
   # for the opt-in WebSocket streaming test only:
   .venv/bin/pip install -r integ-tests/requirements.txt
   ```
3. AWS credentials for the account the stack lives in (`AWS_PROFILE=default`).

## Running

```bash
# Default (read-only + self-cleaning VP registry lifecycle) — safe to repeat:
make integ-tests STACK=lma-integtest1

# Include a REAL Virtual Participant join into a live meeting (Zoom SDK 6 path):
make integ-tests-live STACK=lma-integtest1 PLATFORM=ZOOM \
    MEETING_ID=1234567890 MEETING_PASSWORD=secret

# Include the live WebSocket streaming test (needs a Cognito user's creds):
LMA_TEST_USERNAME=you@example.com LMA_TEST_PASSWORD=... \
    make integ-tests STACK=lma-integtest1

# Or take that user from a Secrets Manager secret instead of the environment
# ({"username": ..., "password": ...}) — how the scheduled run does it:
LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user \
    make integ-tests STACK=lma-integtest1
```

### On a schedule

`make integ-tests-nightly` is what the `nightly_integ_tests` GitLab jobs run, one
third of the files each (`SHARD=1/3`, `SHARD=2/3`, `SHARD=3/3`; see `shard.py`). It
differs from `make integ-tests` in two ways that matter when nobody is watching:
a **skipped test fails the run** (`--no-skips`), so a lapsed secret or a dropped
dependency cannot report green having streamed no audio; and it writes a JUnit
report for the CI UI. It tests an existing stack and does not deploy one.

Afterwards the job summarises its JUnit report with `junit_summary.py` and posts
the result to Slack, on a pass as well as a failure.

See [Scheduled Integration Tests](../docs/scheduled-integration-tests.md) for the
one-time GitLab schedule, CI role, test-user and Slack-webhook setup it needs.

The machinery those behaviours rest on — `cognito_test_user.py`, the `--no-skips`
hook in `conftest.py`, and `junit_summary.py` — is unit-tested in
`test_ci_plumbing.py`, which needs no AWS and runs in the fast pipeline via
`make test-integ-plumbing`.

Or invoke pytest directly:
```bash
AWS_PROFILE=default .venv/bin/python -m pytest integ-tests/ \
    --stack-name lma-integtest1 -m "not live"
```

Stack resolution order: `--stack-name` / `STACK=` → `$LMA_STACK_NAME` → `LMA`.

## Access checks and security tests

`test_role_access.py` and `test_security_access.py` call the stack as throwaway
users: every role at every GraphQL operation, altered and expired tokens, one
meeting as its owner, a user it is shared with and an unrelated user, and the
transcriber, MCP, viewer, identity pool and sign-up entry points. They run in
the nightly suite, or alone with `make stacktest-rbac STACK=<name>`, and write
`scratch/api-test-results/report.md`. `make stacktest-zap` runs the OWASP ZAP
scan. What each checks, what they create and change, and how to read their
reports: [Security Testing](../docs/security-testing.md). Their helpers are
unit-tested in `test_security_helpers.py` (no AWS, `make test-integ-plumbing`).

### The REST API and the realtime WebSocket API

The tests call the LMA API as the stack's own clients do: the REST API
(`ApiBaseUrl`) and the realtime WebSocket API (`RealtimeUrl`), both read from
the stack's outputs. The SDK's `client.api` uses the REST API on a stack that
has it; the probes' GraphQL helpers send each document through
`lma_api_http.graphql_call`, which posts its root field to `POST
<ApiBaseUrl>/op/<field>` (user tokens) or `/iam/op/<field>` (SigV4) and answers
in the GraphQL response shape (`{"data": ..., "errors": [...]}`). Live
delivery is checked with `realtime_client.py` (protocol v1: `Subscriber` takes
the web UI's subscription documents; `changes_since` reads the journal).

`test_realtime_access.py` checks who may connect, who may
subscribe to what, what reaches each subscription after a write through the
REST API, and that an Admin changing a user's role or deleting the user closes
that user's connection and that the tokens they held are refused afterwards
(it is part of `make stacktest-rbac`). It creates throwaway users and a meeting
and delete them afterwards.

`test_realtime_journal_references.py` streams one short meeting, reads its
transcript back through `changesSince` from a cursor taken before it started,
then deletes the transcript (the transcript deletion function, with a
scheduled deletion's input) and the meeting (`deleteMeetings`), and checks that
`changesSince` answers no transcript line and nothing of the meeting after
each, and that the journal table itself holds no transcript text.

The browser probes open pages through `ui_browser.py`, which names each request
a page makes by its API field and records the page's WebSockets.
`LMA_REALTIME_MODE=poll` makes the web UI read `changesSince` every few seconds
instead of holding the realtime WebSocket (it sets the UI's
`localStorage['lma.realtimeMode']` before the page loads); `make
integ-tests-poll-mode STACK=<name>` runs the meeting-page probes that way, with
`--no-skips`. Run them with this checkout's SDK on the path (`PYTHONPATH=lib/lma_sdk`)
when the venv's SDK is installed from another checkout.

`test_live_meeting_ui.py` (opt-in, `LMA_TEST_LIVE_MEETING_UI=1`; Playwright with
Chromium and the Cognito test user) streams a two-channel Amazon Polly
conversation of about a minute to the WebSocket transcriber while the meeting's
page is open, and checks that the lines spoken after the page loaded appear in
it while the meeting is live, that the page takes them from the realtime
WebSocket API (and requests nothing from an AppSync endpoint), and that a question typed into the
meeting assistant chat is answered with tokens streamed into the page. In poll
mode it checks the lines and the whole answer instead.

```bash
LMA_TEST_LIVE_MEETING_UI=1 .venv/bin/python -m pytest integ-tests/test_live_meeting_ui.py \
    --stack-name <name> --no-skips
```

## What each test covers

| Test | Validates | Batch risk it guards |
|------|-----------|----------------------|
| `test_stack_status_is_complete` | stack is in a `*_COMPLETE` (non-rollback) state | deploy sanity |
| `test_required_output_present[*]` | key CFN outputs exist & non-empty | UI/extension wiring |
| `test_transcriber_alb_targets_healthy` | transcriber ALB target group has a HEALTHY target (server passing `/health/check`) | **Fastify 3→5 boot** |
| `test_transcriber_ecs_service_running` | transcriber ECS service has running tasks, not crash-looping | **Fastify 5 runtime stability** |
| `test_api_reachable` | IAM-signed query succeeds (REST API's IAM route) | LMA API data plane |
| `test_kds_pipeline_creates_meeting` | synthetic START on Kinesis → CallEventProcessor → meeting row in DynamoDB | **the call event processor's API writes** |
| `test_meeting_events.py` *(module; every test in it)* | a temporary rule and SQS queue on the meeting event bus receive Meeting Started, Summary Ready and Meeting Ended for a synthetic meeting driven through Kinesis, and Virtual Participant Status Changed for a synthetic Virtual Participant record moved to `MANUAL_ACTION_REQUIRED`; every event carries only the contract's fields and no meeting content, and a write that leaves the status alone publishes nothing. Skips when `EnableMeetingEvents` is `false`. Self-cleaning | meeting lifecycle events (docs/meeting-events.md) |
| `test_meeting_chat_segment_is_stored_read_and_deleted` | a synthetic MEETING_CHAT segment on Kinesis is stored with an expiry, returned by `getTranscriptSegments`, left out of FetchTranscript, and removed by the transcript deletion function | meeting chat in the transcript (enum, processor gates, readers, deletion) |
| `test_deleted_meeting_events.py` | a synthetic meeting is stored and deleted, its END and recording link are put on Kinesis, and a second meeting's START is put behind them with the same partition key: the second meeting is stored within 12 s, the deleted meeting stays deleted, and the CallEventProcessor logs both events as dropped for a meeting that is not stored and reports neither as a batch item failure (needs `LogLevel` INFO or DEBUG). No Cognito user. Self-cleaning | the Call Event Processor's handling of events for a deleted meeting (`execute_process_event_api_mutation`) |
| `test_synthetic_meeting_kit.py` | the synthetic meeting kit (`scripts/synthetic_meetings/`) replays its `retrospective` meeting through Kinesis at fast pace, left live: the meeting row has the script's title (as the start of its CallId), agenda, meeting context, Owner and `synthetic-meeting` label; every turn is stored as a final segment with the script's speaker, channel, text and times, and the chat message on `MEETING_CHAT`; the kit's `--cleanup` then leaves nothing of the meeting. No Cognito user, no model call | the kit other tests and manual testing drive meetings with; the START/segment shapes it shares with the Virtual Participant |
| `test_recording_header.py` *(Cognito test user; playback opt-in, `LMA_TEST_RECORDING_PLAYBACK=1`)* | eight seconds of the 8 kHz stereo call streamed with `shouldRecordCall` on the START and an END of only `callEvent` and `callId` → the stored WAV declares 8000 Hz, 32000 bytes/s, 2 channels, 16 bits, and data and RIFF sizes that match the file; with the flag, headless Chromium's `<audio>` reaches `canplay` with the file's duration; the meeting, its items and the recording are removed | the recording's WAV header (`recordingSampleRate` in the transcriber's `utils/wav.ts`, used at END by `session-lifecycle.ts`) |
| `test_ws_stream_connects` *(opt-in)* | stream audio over the live `wss://.../api/v1/ws` and stay OPEN | **@fastify/websocket 11 upgrade ordering (the WS 500 regression)** |
| `test_vp_registry_lifecycle` | VP create → get → list → end via the LMA API (no meeting) | VP CRUD surface |
| `test_vp_deploy_time_components.py` *(skips on `MICROVM`)* | on `EC2` or `FARGATE`, the task definition runs the image `ImageBootstrap` completed: tagged `lma-components-<key>`, one layer more than the published image, its SOCI index bound to the new manifest | the components added at deployment (`deploy-time-components.json`) |
| `test_vp_launch_access.py` *(launch case opt-in, `LMA_TEST_VP_START_MEETING`)* | as throwaway users (two Users and an Admin, deleted afterwards): the web UI's identity pool credentials are refused StartExecution and StartSyncExecution on the Virtual Participant launch state machine; a User's scheduled Virtual Participant records the User's own sub whatever the request names; another User does not list it and is refused reading, starting, ending and deleting it, the owner and the Admin list it, the owner cannot Start now a scheduled one, and the owner's delete removes the row and its schedule. With `LMA_TEST_VP_START_MEETING='<PLATFORM> <meeting id or URL>'` (an ended meeting will do) the owner's Start now launches a Virtual Participant once, another User's is refused, and the VP is ended and deleted afterwards (a few minutes; it places one VP) | `startVirtualParticipant`, the identity pool role, and the owner rules of the VP operations |
| `test_vp_live_join` *(opt-in)* | VP actually joins a real meeting and leaves `INITIALIZING` | **@zoom/meetingsdk 4→6** |
| `test_vp_live_meeting.py` *(opt-in, `LMA_TEST_VP_LIVE_MEETING=1`)* | a VP launched as `lma vp create` launches one joins a real meeting nobody else attends, starts transcribing, and gets a meeting record; left alone it leaves by itself as `COMPLETED` (`attendees-left`); ended from LMA it shows the end reason and a clean status; the meeting record ends both times | the VP's join, its empty-meeting exit, and the end path, against a real platform |
| `test_vp_consent_objection_leave.py` *(opt-in, `LMA_TEST_VP_LIVE_MEETING=1` and `LMA_TEST_CONSENT=1`; Cognito test user)* | with Meeting Consent set to Notify and **Virtual Participant leaves after an objection** on (in the active profile, put back afterwards), a VP launched for the Cognito test user starts transcribing in the real meeting and its consent record; an objection then recorded with `recordMeetingConsentEvent` signed in as that user (the meeting's owner), as **Record an objection** does, is on the record as source `ui` with status `objected`, the VP leaves as `COMPLETED` with the trigger `consent-objection` and *"Left after <name> objected to recording."*, and, where evidence screenshots are kept, the record holds the screenshots taken after the objection | the VP's poll of the consent record, its leave after an objection that did not come through the chat, and the row's exit, against a real platform |
| `test_meeting_preparation.py` | a VP scheduled a day ahead with labels, audience, meeting context and checklist stores them, and an edit before it starts changes them (one input over a limit refused; the VP is cancelled afterwards); a synthetic START carrying them creates a meeting that has them; a status set for a user survives a checklist replace and cannot be changed by the assistant; the transcript deletion function removes each evidence quote and keeps its segment id and time. With `LMA_TEST_VP_LIVE_MEETING=1` it also schedules a VP six minutes ahead, edits it, and checks the meeting it creates in the real meeting has the edits | the meeting preparation resolver, the VP create and scheduled-edit pipelines, the START path, and transcript deletion |
| `test_browser_extension.py` *(opt-in, `LMA_TEST_BROWSER_EXTENSION=1`)* | the extension the stack serves, loaded into headless Chromium (Playwright; `pip install -r lma-browser-extension-stack/e2e/requirements.txt` and `python -m playwright install --no-shell chromium`), signs in on the Cognito hosted page as a throwaway user from `scripts/ux_test_session.py` (deleted afterwards), captures a local stand-in meeting tab and a fake microphone, and the meeting it creates is owned by that user with transcript on both channels; the owner then continues it with `reopenMeeting` and a second session, whose segments land after the session's offset; the served manifest's version is one Chrome accepts. The meeting is deleted afterwards unless `LMA_TEST_KEEP_MEETING=1` | the extension's sign-in, tab and microphone capture, and continuing a meeting it created |
| `test_vp_join_method.py` | a Teams Virtual Participant scheduled a day ahead (never launched, cancelled afterwards) is given the join method `browser:acs-refused:5723` with `updateVirtualParticipant`, as a VP writes it after admission, and the meeting page's own `listVirtualParticipants` document (read from the UI's query file) returns it to the caller that owns it, as the meeting page sends it as the signed-in owner (the VP is created without an `owner` input, so the IAM caller is recorded as its owner) | the VP list resolver and the meeting page's query for the **Join method** row |
| `test_vp_viewer_fields.py` | a throwaway User (the owner) and a throwaway Admin, deleted afterwards, and a Virtual Participant the User schedules a month ahead (never launched, deleted afterwards with `deleteVirtualParticipants`, which removes its schedule too): the suite's IAM credentials set `vncEndpoint`, `vncPort` and `vncReady` with `updateVirtualParticipant`; the owner and the Admin are each refused every one of those fields and the row keeps its values; the owner's update of `joinMethod` is accepted; the owner and the Admin are each refused a `CallId` and the row keeps none | live viewer address and meeting CallId written only by the Virtual Participant |
| `test_vp_live_view_ecs.py` | on a stack with `VPLaunchType` `EC2` or `FARGATE` (skips on `MICROVM`), a throwaway User (deleted afterwards) and a Virtual Participant launched for that User against a meeting ID that names no meeting (ended afterwards): the task publishes `vncPassword` on its record, `createVncEdgeToken` returns it to the owner, and over the web UI's `wss://<web UI host>/vnc/<vpId>?token=` URL the VNC server asks for VNC authentication, accepts the published credential and refuses another | the live view connects on the ECS launch types |
| `test_vp_spoken_consent.py` *(opt-in, `LMA_TEST_MEET_URL`, `LMA_TEST_CONSENT=1` and `LMA_TEST_SPOKEN_CONSENT=1`)* | with Meeting Consent set to Opt-in, each participant, Read spoken replies on (in the active profile, put back afterwards), a scripted Google Meet guest says *"LMA, I consent."* every 20 seconds after a lead-in; the Virtual Participant sent to the meeting must record a `voice` consent attributed to the guest, with status `granted`, within 2 minutes of the guest's speech beginning at the latest, and the transcript must then get a final speech segment within 2 minutes. It prints the engine the deployment requests for Virtual Participants (the VP log names the one it used) and both timings (about 15 minutes; one guest task and one VP) | the spoken-reply listening session against a real meeting and engine, and transcription after consent on the same engine |
| `test_vp_voice_assistant_wake_phrase.py` *(opt-in, `LMA_TEST_MEET_URL` and `LMA_TEST_VOICE_ASSISTANT=1`)* | with the Virtual Participant section set to the Amazon Nova Sonic voice assistant and wake-phrase activation (in the active profile, put back afterwards), a scripted Google Meet guest asks *"Hey Alex, what is the capital city of Australia?"* every 60 seconds after a lead-in; what the Virtual Participant says into the meeting (its `LOCAL` transcript channel) must name Canberra within 180 s of the questions beginning, and none of it may decline the question as not addressed to the assistant. Prints the Model ID the Nova Sonic Voice Assistant section names and the time to the answer | the deployed Nova Sonic model's reply to the request a wake-phrase activation hands it |
| `test_vp_zoom_participant_list.py` *(opt-in, `LMA_TEST_ZOOM_ROSTER=1` and `LMA_TEST_ZOOM_ROSTER_NAMES`; a Zoom meeting in the live-meeting secret)* | with Meeting Consent set to Opt-in, each participant (in the active profile, put back afterwards), a VP sent to a Zoom meeting that the named attendees have already joined must list every one of them by name among the consent record's `Participants`, with no *Unidentified participant* seat, within about 3 minutes, without any of them speaking or typing (about five minutes; one VP) | the Zoom participants pane reader (or the Meeting SDK's attendee list) against a real Zoom meeting, whose markup the unit tests only assume |
| `test_vp_video_setting.py` *(launch case opt-in, `LMA_TEST_VP_VIDEO_LAUNCH=1`)* | with Meeting Recording › Record Virtual Participant meeting video off (set in the active profile, put back afterwards): the setting read the Create Virtual Participant form makes answers false; a VP scheduled a day ahead that asks for video is stored with `videoRecordingOffReason` `configuration` (one that declines video is stored without one; both are cancelled); and a VP created while the setting is on, then launched against a meeting ID that does not exist after it is turned off, writes `configuration` itself when it starts (opt-in: a few minutes, and it places a VP task; the VP is ended afterwards) | the createVirtualParticipant pipeline's setting check, the form's read, and the VP's own check at start |
| `test_vp_intro_message_setting.py` | the deployed configuration seeder wrote Virtual Participant › Introduction message (`virtual_participant.introMessage`) into the default profile, empty; a message saved to the active profile (changed for the run and put back afterwards), placeholders and all, is in the configuration document resolved as a starting VP resolves it, and saving it empty again resolves to empty. What a VP then posts needs a live meeting and is not asserted | the configuration seeder and the store's resolved read of the new setting |
| `test_desktop_video.py` *(opt-in, `LMA_TEST_DESKTOP_VIDEO=1`)* | a narrated synthetic slideshow streamed as the desktop capture app streams it → one key frame per slide, at the right times, with both images in S3; the meeting assistant reads the last slide | desktop video key frames and the assistant's shared-screen tool |
| `test_browser_video.py` *(opt-in, `LMA_TEST_BROWSER_VIDEO=1`)* | with Meeting Recording and Meeting Consent changed for the run and put back afterwards: the slideshow streamed as the Stream Audio/Video page and as the browser extension (`clientType`) → the settings answer allows video, each stream is acknowledged with `VIDEO_STARTED`, one key frame per slide under each client's `Source`, a video recording and the capture source on the meeting; a meeting continued for a second session records each session's video and places its key frames after the first's; a meeting refused for its consent admits no video, a granted opt-in one does once the grant arrives, and an objection closes the video connection and keeps the video so far; with the setting off, `START_VIDEO` from either client is refused and the audio carries on | the transcriber's browser video admission, key frame source, consent and continued-meeting paths |
| `test_stream_page_video.py` *(opt-in, `LMA_TEST_STREAM_PAGE_VIDEO=1`; Chromium and a display)* | signs in to the web UI in Chromium, switches on **Also record screen video** on the Stream Audio/Video page and streams a canvas slideshow tab for 60 seconds through the page's own capture → the meeting has `CaptureSource` `STREAM_AUDIO`, a video recording, and about one key frame per slide under `Source` `STREAM_AUDIO`, with no slow-key-frame warning | the page's screen capture, MediaRecorder recipe and video connection |
| `test_stream_page_audio.py` *(opt-in, `LMA_TEST_STREAM_PAGE_AUDIO=1`; Chromium and a display)* | signs in to the web UI in Chromium as a throwaway user (deleted afterwards), leaves **Also record screen video** off, and streams a stand-in meeting tab (one channel of a recorded call) and a fake microphone (the other) for about 30 seconds through the Stream Audio/Video page → the START names `STREAM_AUDIO` and no `START_VIDEO` is sent, transcript segments arrive on both channels (`LOCAL` and `REMOTE`), and the meeting ends with an audio recording and no video; a second meeting in Notify mode shows the notice, and the meeting's consent record keeps the notice the page showed. With Meeting Recording › Record meeting audio and Meeting Consent changed for the run and put back afterwards; the meetings are deleted unless `LMA_TEST_KEEP_MEETING=1` | the page's tab and microphone capture, its audio-only start, and its Notify consent step |
| `test_meeting_consent.py` *(opt-in, `LMA_TEST_CONSENT=1`)* | with the Meeting Consent setting changed for the run and put back afterwards: an unconfirmed opt-in stream is refused and captures nothing; an attested one is transcribed, with its attestation, evidence image and evidence check stored; a notify stream stops, and is recorded as objected and ended, on an objection | the transcriber's consent gate on the Stream Audio/Video path |
| `test_consent_evidence_retention.py` | the meetings stream's mapping to the meeting controls function passes the REMOVE records DynamoDB's time to live makes for meeting records; the recordings bucket's `ConsentEvidenceRetention` backstop rule is at least `MeetingRecordExpirationInDays`, rounded up, plus seven days (the stack ships 14); the function, invoked with such a REMOVE record for a synthetic meeting with no record, deletes every version and delete marker in that meeting's evidence folder and leaves a neighbouring folder alone. An actual expiry is not waited for: DynamoDB removes an expired item within a few days, at a time no test chooses. Removes everything it wrote | the consent evidence deletion on a meeting record's expiry, its stream filter and IAM, and the evidence lifecycle backstop |
| `test_consent_evidence_verdicts.py` *(opt-in, `LMA_TEST_CONSENT=1`)* | the deployed evidence verifier, invoked directly on synthetic chat screenshots with the payload the consent resolver sends: an objection then a consent from one participant is `confirmed` by the latest reply and says so; a consent said aloud is not looked for in the chat and nobody is listed as missing; a message under the Virtual Participant's own display name is not read as an objection, or as any reply; a typed reply out of view is `not_visible` and named, with no reply read from a screenshot showing only the notice, both with no event named and when the image was taken for that reply; and with the image taken for one participant's reply, which it shows, another typed reply out of view is named without changing the `confirmed` verdict. Each check is one model call; the images are removed afterwards. Needs Pillow (`requirements-video.txt`) | the evidence verifier's verdicts with the deployment's model |
| `test_hosting_presets.py` | the `team-hosted-external`, `customer-account`, `engagement-full-record` and `engagement-full-record-transcript-deleted` Managed profiles hold every value their presets set; synthetic meetings with a unique label, owned by a temporary user and by another owner, one with another label value and one still in progress, are found by `lma meetings delete` run through the CLI as the temporary user (their own) and as a temporary Admin (every user's); the dry run deletes nothing, the meeting in progress is skipped, and `--confirm` removes each matching meeting's record, list entry, transcript items and files in the recordings bucket and nothing else (the two temporary Cognito users, created with no password and no invitation message, in the default run, and the meetings are removed afterwards). With `LMA_TEST_HOSTING_ASSISTANT=1` it also sets **Participant use: who may ask** to Off for the run (put back afterwards) and checks a meeting-chat request is refused while the meeting page's is answered | the configuration seeder's Managed profiles; the SDK's meeting search and the per-meeting delete path; the meeting assistant's requester check |
| `test_meeting_data_point_in_time_recovery.py` | read-only: each meeting content table of the AI stack (meetings, Virtual Participant, Virtual Participant task registry, troubleshooting jobs, and voice enrollment where deployed), the AI stack's MCP API key table where deployed and the Cognito stack's sign-in table report point-in-time recovery off when `MeetingDataPointInTimeRecoveryDays` is 0 and on with that recovery period otherwise, and the configuration table, the voice consent log, the skills table and the OAuth state table keep 35 days (skips on a stack that predates the parameter) | the `MeetingDataPointInTimeRecoveryDays` wiring from the main stack to the AI and Cognito stacks' tables |
| `test_transcriber_token_protocol.py` | seconds, creates nothing: through the stack's CloudFront WebSocket endpoint, a connection whose URL carries no token, offering `lma-transcriber` and the test user's tokens as subprotocols, opens, is answered with the `lma-transcriber` subprotocol and answers `CONSENT_SETTINGS`; the query string form still opens and answers with no subprotocol; the synthetic meeting kit's connection opens on its first attempt, with the subprotocols (needs a Cognito test user, `pycognito` and `websockets`; skips without them); `GET /api/v1/capabilities` answers 200 without a token, naming `lma-transcriber`, uncached and readable from any origin, and still does after a connection offering a token the user pool did not sign is refused with 401 (needs only the stack outputs, and `websockets`) | the transcriber's subprotocol token reading and answer (`utils/token-protocol.ts`), its capabilities document and that path's exemption from authentication (`utils/request-auth.ts`), the distribution's forwarding of `Sec-WebSocket-Protocol`, and the Python clients' subprotocol connection (`scripts/synthetic_meetings/delivery.py`, `transcriber_auth.py`) |
| `test_web_app_client_sign_in.py` | read-only, seconds, no test user: the web app client (`CognitoUserPoolClientId`) lists the browser extension's redirect address, and `http://localhost:3000/` only on a stack deployed with `EnableBrowserExtensionLocalSignIn=true` (otherwise no `http://` callback at all); the hosted UI answers an authorization request with the extension's redirect address and an S256 code challenge with its sign-in page, and does not for the local address unless the stack enables it | the web app client's callbacks in `lma-cognito-stack.yaml` and the `EnableBrowserExtensionLocalSignIn` wiring from `lma-main.yaml` |
| `test_asr_consent_hotwords.py` *(opt-in, `LMA_TEST_ASR_HOTWORDS=1`)* | about three minutes of ASR MicroVM time; skips without the ASR MicroVM stack: on a MicroVM acquired through the stack's launcher, Polly replies addressed to "LMA" (four voices) and sentences without it, narrow-band with noise at 10 dB SNR, are streamed in real time to a session with `hotwords: ["LMA"]` and to one without; the `ready` echo reports the hotword only for the first, which recognises "LMA" in at least as many replies as the second and in at least 10 of 12, and writes it for no other sentence; both counts are printed; the MicroVM is released afterwards | the hotword the Virtual Participant's spoken-reply listening session asks for on the ASR MicroVM engine, and that other sessions are unbiased (#1096) |
| `test_asr_listening_session.py` *(opt-in, `LMA_TEST_ASR_SESSIONS=1`)* | about three minutes of ASR MicroVM time; skips without the ASR MicroVM stack: a MicroVM acquired through the stack's launcher is streamed, in real time, Polly speech of one speaker saying *"LMA, I consent."* between another's sentences, first in a session without speaker labels (as the Virtual Participant's spoken-reply listening session runs) and then in a session with them on the same MicroVM (as transcription after consent does); in each, every turn comes back as a final result within 5 s of its end and before the stream ends, with no audio dropped, and in the second the two voices get two different speaker labels where the bundle has them; the MicroVM is released afterwards | the ASR MicroVM engine's finals for the consent listener and for transcription that follows it on one MicroVM (#1095, #1099) |
| `test_asr_image_build_log.py` | read-only, seconds; skips without the ASR MicroVM stack: for each build of the ASR image's newest active version, its log stream shows the `/ready` 200, then `resumed after about <n>s paused` from the MicroVM restored from the snapshot, `validate requested (request 1)` and `validate workloadExercised=True`; an image built before these lines existed, or whose build logs have expired, is skipped | the ASR image hooks in `lma-asr-microvm-stack/source/asr_microvm/hook_server.py` and the image's `Hooks` in `lma-asr-microvm-stack/template.yaml` |
| `test_bucket_lifecycle.py` | read-only, seconds: the logging bucket is versioned, expires log files after 180 days, and removes noncurrent versions after a day and delete markers with no version behind them; where the stack created the recordings bucket, its audio and video rules expire objects after `AudioRecordingExpirationInDays` and it has the same noncurrent version rule | the logging and recordings buckets' lifecycle rules in `lma-main.yaml` |
| `test_backend_api_functions.py` | read-only, seconds: the transcriber's and the Virtual Participant's task roles grant `lambda:InvokeFunction` on the API function the main stack passes each as `LMAApiFunctionArn`, separate functions, and no `execute-api` action; invoked with the runner's credentials, the transcriber's function answers `getCall` of a meeting that does not exist with 200 and null, and refuses `listMeetingWhiteboards` (not on its field list) and an event naming an `identity` with 403; the Virtual Participant's refuses `reopenMeeting` and answers `getCall` (skips without a Virtual Participant) | the backend API functions in `lma-ai-stack/deployment/lma-ai-api.yaml` (`lma_api/backend.py`), the task roles' grants, and their `LMAApiFunctionArn` wiring from `lma-main.yaml` |
| `test_meeting_assist_iam.py` | read-only, seconds: every `execute-api:Invoke` resource in the meeting assistant role's inline policies is a single field of the IAM route (`/prod/POST/iam/op/<field>`) of the REST API the main stack passes to the meeting assistant stack as `LMARestApiId` | the meeting assistant role's REST API grant in `lma-meetingassist-setup-stack/template.yaml` and its `LMARestApiId` wiring from `lma-main.yaml` |
| `test_meeting_assist_layers.py` | read-only, seconds: the meeting assistant function has its boto3, Strands and configuration layers, and the MCP servers layer the AI stack records in its `MCPServersLayerParameterName` parameter is the one attached (none required when the record is `none`), and the attached MCP servers layer holds no Strands, boto3, botocore or s3transfer distribution (downloads the layer; when none is attached and the record is `none`, no MCP server is installed and it skips, allowed under `--no-skips` as an `optional_feature`) | the MCP layer build's attach step in `lma-ai-stack/deployment/lma-ai-stack.yaml` and the meeting assistant's `MCPServersLayerArn` layer in `lma-meetingassist-setup-stack/template.yaml` |
| `test_meeting_participants.py` | four throwaway users (an Admin, the owning User, a second User and a Participant), created with a permanent password and no invitation message, sign in with SRP; a START with a participant list, owned by the first User, creates a meeting that carries the list; `getMeetingParticipantAccounts` answers the owner, a User, `account` for each listed address with an account and `none` for the other, and an Admin Admin, User, Participant and none; the second User is refused by the resolvers and the Participant by AppSync for all three participant list operations; `createParticipantAccounts`, as the owner, creates a Participant account (each run sends one Cognito invitation, to a throwaway `example.invalid` address, to the stack's allowed domain, or to `LMA_TEST_PARTICIPANT_EMAIL` with a per-run `+tag`) for the one listed address without one, answers `exists` when asked again and refuses an unlisted address; `updateCallParticipants` replaces the list, and a person added to the existing meeting's list is shared with by Meeting Sharing; named by `VirtualParticipantId`, it changes a never-launched Virtual Participant's own list, then, once its row names the meeting, the meeting's list; an Admin's `createUser` with `inviteToMeeting` adds the new address to the list (a second Cognito invitation per run, to an address chosen the same way); a scheduled Virtual Participant's list is read before its meeting exists (the users, the created accounts, the meeting, its list row, the daily count and the Virtual Participant row are removed afterwards; needs `pycognito`) | the participant list from the VP's START through the call event processor; the meeting preparation and user management resolvers' owner, list and Participant-only checks |
| `test_upload_failure_reason.py` | a throwaway User, created with a permanent password and no invitation message, signs in with SRP and starts two uploads with `createUploadMeeting`, PUTting a text file named `.mp3` to each presigned URL: the first's transcription job starts and fails, and the meeting ends with the damaged-or-unsupported-file sentence as its `FailureReason`; for the second, the UploadJob row's language is replaced with one Amazon Transcribe does not accept before the PUT, the job cannot start, and the meeting ends at once with the language sentence. Both are `ENDED`, `getCall` answers the reason to the owner, and the reason is one of `lma_upload_failures`' sentences while the UploadJob row keeps the service's text (the user, the meetings, their UploadJob rows, pending uploads and the failed job are removed afterwards; a few minutes; needs `pycognito` and `graphql-core`) | the upload processor's and finalizer's failure reasons, `FailureReason` through the call event processor's END and `updateCallStatus`, and `getCall` |
| `test_meeting_file_names.py` | two meetings stored through the CallDataStream, the second's CallId differing from the first's but naming its files with the same file name: the `sn#<file name>` row names the first meeting with its `ExpiresAfter`, still names it after the second is stored and after the second is deleted with `deleteMeetings`, and is removed when the first is deleted (both meetings removed whatever happens; seconds) | the file-name row createCall records and meeting deletion removes |
| `test_meeting_deletion_files.py` | two meetings stored through the CallDataStream, the second's CallId the first's followed by one more character, each with a recording (a WAV and its raw audio) and the transcript and summary files the summary step writes, put straight into the recordings bucket under the producers' names; the first is deleted with the meeting controls function's `deleteMeetings`, as the meetings list deletes it: no version of any of its files is left, and every file of the second meeting is still there (both meetings and their files removed whatever happens; no Cognito user, no model call; seconds) | the meeting deletion's file deletion by exact key in `meeting_controls_resolver` (docs/privacy-and-data-handling.md, Deleting a meeting) |
| `test_meeting_deletion_purge.py` *(skipped on a stack without the transcript knowledge base; a few minutes, most of it the ingestion)* | a meeting stored through the CallDataStream, its summary file written under the summary step's name and ingested straight into the transcript knowledge base until `INDEXED`, and, written as the advance consent resolver writes them, one person's consent to the meeting, another's request to be added with its pointer, and a third's consent for every meeting that the meeting counted (`AppliedAt`); the meeting is deleted with `deleteMeetings`: the consent to it, the request and the pointer are gone, the consent for every meeting is kept without the meeting in `AppliedAt`, the knowledge base answers `NOT_FOUND` for the summary within four minutes, and the transcript deletion function logged removing it; a second meeting's transcript and summary files, both indexed, then the transcript deletion function invoked as its schedule invokes it: the transcript's entry is `NOT_FOUND` and the summary's still `INDEXED` (meetings, rows, files and entries removed whatever happens; no Cognito user; no Retention setting changed) | the meeting deletion's consent removal (`meeting_controls_resolver/meeting_consents.py`), its request to the transcript deletion function and that function's `meeting-deleted` trigger, the transcript deletion's knowledge base removal, and their IAM (docs/privacy-and-data-handling.md, Deleting data) |
| `test_session_recording_links.py` *(second test: Cognito test user, Meeting Consent off)* | a meeting stored through the CallDataStream with a recording link, then the transcriber's event for a further recording of the same session (`AdditionalRecording`), with a WAV and its raw audio for each put into the recordings bucket under the transcriber's names: `RecordingUrl` still names the first recording, `RecordingUrls` lists both with session 1 beside each in `RecordingUrlSessions`, and deleting the meeting with `deleteMeetings` leaves no version of any of the four files (no Cognito user, no model call; seconds). The second test streams the bundled call twice to one meeting through the live transcriber with `shouldRecordCall`: the second connection's recording is stored beside the first as `<name>_<timestamp>.wav`, the record lists both under session 1 without replacing `RecordingUrl`, and the meeting's deletion removes both WAVs and their raw audio (about a minute). Meetings and files removed whatever happens | linking a session's separately stored recording (`recordingLink` in the transcriber's `utils/recording-upload.ts`, `AdditionalRecording` in `updateCall.request.vtl`) and deleting it with the meeting (`meeting_controls_resolver`) |
| `test_upload_meeting_id.py` | a throwaway User, created with a permanent password and no invitation message, signs in with SRP; a meeting owned by another account is stored through the CallDataStream, and the User starts an upload whose request names that meeting's ID as `callId`, with nothing PUT to the presigned URL: the answer's `callId` is a new ID, the UploadJob row and the presigned key are under it, no UploadJob row is stored under the given ID, and the other meeting's `CallId`, `Owner` and `CreatedAt` are unchanged (the user, both UploadJob rows and the meeting are removed afterwards; seconds; needs `pycognito` and `graphql-core`) | `createUploadMeeting`'s server-made meeting ID (upload_meeting_initiator) |
| `test_upload_media_constraints.py` | a throwaway User, created with a permanent password and no invitation message, signs in with SRP; `createUploadMeeting` is refused for an unlisted `audio/` type, a `meetingDateTime` in year 9999 and one before 1970, and accepts `audio/webm;codecs=opus`, returning `audio/webm` and a pending key ending `.webm`, and `video/quicktime`, keyed `.mp4`, with nothing PUT; a meeting the User owns is stored through the CallDataStream with a WAV recording stored under another Content-Type and its own Content-Disposition, and the link `getMeetingRecordingLinks` signs for it serves `audio/wav` with an inline disposition naming the key's file (the user, the UploadJob row, the recording and the meeting are removed afterwards; seconds; needs `pycognito` and `graphql-core`) | `createUploadMeeting`'s accepted media types and meeting dates (upload_meeting_initiator) and recording-link response headers (participant_meeting_resolver) |
| `test_assistant_attachments.py` | the recordings bucket's `AssistantAttachmentCleanup` lifecycle rule expires `lma-assistant-attachments/` after one day (read from the deployed bucket; the lifetime itself is not waited for); two throwaway Users who may both open one throwaway meeting (its owner and a User it is shared with), created with a permanent password and no invitation message, sign in with SRP; the owner attaches a small text file with `createAssistantAttachmentUpload` and a PUT to the signed link, which refuses a body of another size; over IAM, `getAssistantAttachment` finds the file for the owner and not for the shared User with the same ids, and the shared User calling it directly is refused; the owner's question about the file is answered with the codeword it holds and the shared User's identical question, naming the same conversation and file, is not (that part skips where the meeting assistant is not deployed); the users, the meeting and the file are removed afterwards; needs `pycognito` and `websockets` | `createAssistantAttachmentUpload` and `getAssistantAttachment` in the chat attachments resolver; the attachments on `sendChatMessage`, the orchestrator's request and the meeting assistant's `read_attached_file` tool |
| `test_meeting_assistant_chat_scope.py` | three throwaway users who may all open one throwaway meeting (its owning User, a User it is shared with and an Admin), created with a permanent password and no invitation message, sign in with SRP and subscribe over the realtime WebSocket API to `onAddChatToken` for one message of the meeting and to `onSendChatMessage`; a token published over IAM for each of them in turn as the person who asked reaches that person only; a question the shared User asks with `sendChatMessage` returns them as its `Requester`, and its answer's tokens and its own message reach them and nobody else, although every subscriber names the message (that part skips where the meeting assistant is not deployed); the users, the meeting record, its list row and transcript items are removed afterwards; needs `pycognito` and `websockets` | the chat subscriptions' requester filter in `meetingAccess.js`; `Requester` on the chat interface's result, the orchestrator's request and the meeting assistant's published tokens |
| `test_daily_request_limit.py` | a throwaway User and Admin, created with a permanent password and no invitation message, sign in with SRP; the User owns a throwaway meeting with one transcript segment. The limits are read from the deployment's Meeting Assistant section and never changed. With the User's count for today written at `dailyRequestsPerUser`, `sendChatMessage`, `regenerateCallSummary` and `deriveCallAgenda` are each refused with the reset time (00:00 UTC) and the count does not move; with no count, a question is accepted and counted once, its `MeetingAssistant` metering record names the User (`RequestedBy`) once answered, and `getCallCost` lists the User in `RequesterTotals`; an Admin's question leaves no count while `dailyRequestsPerAdmin` is 0. Skips where `dailyRequestsPerUser` is 0; the answer part skips where the meeting assistant is not deployed. The users, their counts and the meeting are removed afterwards; a few minutes; needs `pycognito` | `lma_request_limits` in the chat interface, the summary regenerator and the agenda deriver, their `usr#` grants and configuration reads; `RequestedBy` through the orchestrator to the meeting assistant's metering records; `RequesterTotals` in `getCallCost` |
| `test_live_pass_cadence.py` | one synthetic meeting with live guidance on (the recorded checklist and transcript), owned by a synthetic username, fed through the call data stream with the stack's own Live guidance settings read, not changed: two segments, then about 20 seconds later enough to make up **New transcript segments a run needs**, start a run before the first segment's follow-up could have started (**Seconds between runs** and five seconds after the first segment), so the run was started by the meeting's shared count (when it started is the state row's `LastRunAt`; a run that counted without reading the segments because its model call failed is reported as a warning, and the later observations count runs from what it left); three more segments after that run, then silence, are read by a follow-up about one interval later, before the meeting ends; 15 seconds short of an interval after that follow-up, fewer segments than a run needs queue no run and the gate row keeps the follow-up's start as its last run, and once an interval has passed since the follow-up, enough more to make up the number are read by a run before an interval has passed since speech resumed (three model calls, about seven minutes with the shipped interval; the meeting's rows are removed afterwards) | the call event processor's run gate (the meeting's shared gate row, shared_gate_step), what each run records on it (lma_live_pass) and its follow-up schedules; the analyzer's `pause` trigger |
| `test_participant_access.py` | three throwaway users (the owning User, a Participant on the meeting's participant list and one not on it), created with a permanent password and no invitation message, sign in with SRP; a START with a participant list creates a meeting, whose transcript is seeded through the call data stream (a spoken line and a meeting chat line) and which is given an owner-only meeting context, label and meeting assistant answer directly; Meeting Sharing shares it with the listed Participant (recorded in `AutoSharedWith`), not the owner; `getParticipantMeeting` and `getParticipantMeetingTranscript`, as the listed Participant, answer the view's fields only, without the owner-only material, and `listParticipantMeetings` lists the meeting; `onAddParticipantTranscriptSegment` delivers a new line and refuses a selection beyond the view and a Participant the meeting is not shared with; the unlisted Participant is refused every view operation, both Participants the member operations at the field, and the owner the view at the field; a share saved through `shareMeetings` on condition of the list read gives every transcript line (forty more seeded) the new list and clears the meeting's `SharingFanout` marker, and one whose expected list is stale is refused with `SharingListChanged` and changes nothing; a share made by hand stays when the listed Participant is taken off the list, whose own share goes (the users, the meeting record, its list row and transcript items are removed afterwards; needs `pycognito` and `websockets`) | Meeting Sharing from the meetings table's stream through the meeting controls function; the Participant view resolver, its allowlist and its sharing check; the Participant transcript subscription's sharing filter; the share dialog's conditional save and its item fan-out |
| `test_account_names.py` | five throwaway users (an Admin, the owning User and three Participants listed on the meeting by address only, with no names), created with a permanent password and no invitation message, sign in with SRP; a Participant sets their own display name and short name (`updateMyAccountNames`, read back from `listMyAdvanceConsents`) and is refused six short names, the Admin sets another Participant's (`setUserAccountNames`), and the third sets a short name the second also goes by; the owner finds the first by the start of their display name, the second by a short name in another case and the third by the start of their address (`searchAccounts`: each with display name and address only), the middle of a name finds nothing, two characters are refused, and a Participant is refused at the field; with the runner's credentials an assumed role (the consent API's backend role), each Participant gives a consent for the meeting, its opt-in consent is started, an attendee showing the shared short name is not matched, and attendees shown by the first one's display name and the second one's own short name are recorded as consented under their consents (`MatchBasis` `display_name`, `MatchedNameSource` `display_name` and `short_name`, no address on the record), which, with the notice recorded as posted as a Virtual Participant records it, allows capture (the names are cleared and the users, their consents, the names and their search entries, the meeting record and its list row are removed afterwards, by key; needs `pycognito`). The matching part is skipped where Meeting Consent › Allow consent given in advance is off | the names accounts go by in meetings (advance consent resolver and user management), the account search, and the meeting consent resolver's matching by those names |
| `test_account_phone_numbers.py` | four throwaway users (an Admin, the owning User and two Participants listed on the meeting by address only), created with a permanent password and no invitation message, sign in with SRP; one Participant keeps a fictional phone number on My consents (`updateMyAccountNames`), normalised to its digits with the country code and waiting for confirmation, a number without a country code is refused, the Admin sets the other's (`setUserAccountNames`), confirmed at once, and sees the first one's as not confirmed in `listUsers`; with the runner's credentials an assumed role (the consent API's backend role), both give a consent for the meeting, its opt-in consent is started and its notice recorded, and the attendees are listed as a Virtual Participant lists them (`setMeetingConsentParticipants`): a Zoom-style label of the first number (`1202****123 (Guest)`) is not matched while the number waits, a label showing only the digits both numbers share matches nobody once it is confirmed, and the Zoom-style label is then recorded as consented under the first Participant's consent with `MatchedNameSource` `phone_number` and `MatchedPhoneNumber` masked but for its last three digits, with no full number and no address on the record (the names and numbers are cleared and the users, their consents and names, the meeting record and its list row are removed afterwards, by key; needs `pycognito`). The matching part is skipped where Meeting Consent › Allow consent given in advance is off | the phone numbers kept with an account's names (advance consent resolver and user management) and the meeting consent resolver's matching of a phone label to them |
| `test_admin_consents.py` | throwaway users (an Admin, the owning User and three Participants), created with a permanent password and no invitation message, sign in with SRP; each Participant gives a consent for every meeting on the deployment and the first sets a display name; a START lists the first Participant on a meeting; the Admin finds each consent by the start of the address with the display name (`listAllAdvanceConsents`), filters by scope and state, and pages with `NextToken`; the three admin operations are refused at the field to the User and a Participant; with the runner's credentials an assumed role, the meeting counts the Participant's consent for it, the Admin withdraws it with a note (`withdrawAdvanceConsentAsAdmin`), the Participant's My consents shows `withdrawn_by_admin` and the note, and the meeting records an objection within a minute; the Admin erases the first Participant's consent records (`deleteAdvanceConsentRecords`): none is left, and the audit entry names the consent ids and count without their content; deleting the second Participant keeps their consent, withdrawn (`account_deleted`), deleting the third with `deleteConsentRecords` removes theirs with an audit entry, and an account created again with the second one's address sees none of the earlier account's consents (the users, every item under their addresses, the audit entries and the meeting record and list row are removed afterwards; needs `pycognito`). Skipped where Meeting Consent › Allow consent given in advance is off | the advance consent resolver's Admin operations, the `TypeDateIndex` entries of consents, user management's erasure on deletion, and the account binding of consents |
| `test_pre_meeting_consent.py` | three throwaway users (the owning User, a Participant on the meeting's participant list and one not on it), created with a permanent password and no invitation message, sign in with SRP; a START with a participant list creates a meeting, given a label directly; the listed Participant reads the meeting's consent page (`getAdvanceConsentInvitation`: the meeting, its organizer, its labels and the exact text with its SHA-256), is refused a consent for any other text, gives a consent for the meeting (stored under their address with their account's sub, the scope, the times, the text and no device details unless the setting keeps them), is refused a standing consent beyond the deployment's longest period, gives one for the organizer's meetings with the label until a date 30 days ahead, lists it on My consents and withdraws it (the record stays, marked withdrawn, and no longer covers the meeting), while the other Participant can neither see nor withdraw it; the unlisted Participant is told only that they are not listed, is refused a consent, and asks to be added, which publishes one `participant_list_request` notification on the meeting that the owner reads, and is not published again when asked again; a request kept on a never-launched Virtual Participant before its meeting exists is published to the meeting by the START that creates it, and the deployed `getVirtualParticipant` resolver, the read that START makes, is a consistent read; nothing is stored about the unlisted Participant's consent; with the runner's credentials an assumed role (the consent API's backend role, as the Virtual Participant's), the meeting's opt-in consent is started and the attendee listed by a display name matching the list, which records the consent given in advance for them (source `pre_meeting`, basis `display_name`); capture stays withheld until the notice is recorded as posted and is allowed then, an unlisted attendee withholds it again, and withdrawing the consent records an objection on the meeting within a minute; last, the unlisted Participant, with no meeting named, gives a consent for every meeting on the deployment until a date (refused past the longest period) and one for the owner's meetings with the label by the address typed, sees both on My consents and withdraws one, which the other Participant cannot (the users, their consents, the request, its daily count, the meeting record, its list row and its notifications are removed afterwards, by key; needs `pycognito`). Skipped where Meeting Consent › Allow consent given in advance is off | the advance consent resolver's list check, text hash check, period and label checks, standing consents given with no link, own-records rule and request to be added; the meeting notification it publishes |
| `test_user_last_sign_in.py` | a temporary Admin and a temporary user, created with a permanent password and no invitation message, each sign in with SRP as the web UI does; `listUsers` (as the Admin) returns a last sign-in time for both from this run, with their roles, and `lma users list --format json` and `--format csv`, run through the CLI, list the same times; `deleteUser` removes the user's sign-in item with the user (both users and their items are removed afterwards; needs `pycognito`) | the Cognito stack's PostAuthentication trigger and sign-in table; the user management resolver's last sign-in join and delete; the SDK's `client.users` |
| `test_user_last_active.py` | a temporary Admin signs in with SRP; the sign-in table has a last active time from the sign-in; with it moved an hour back, a refresh-token renewal sets it again, and `listUsers` and `lma users list --format json` report that time; with it moved back again, one MCP call with a newly generated API key sets it again and `listMCPApiKeys` reports the key's `lastUsedAt` (the MCP part skips on a stack without the API key endpoint; the user, their item and the key are removed afterwards; needs `pycognito`) | the pre token generation trigger's last active write; the MCP API key authorizer's last use writes; the user management resolver's and the key manager's new fields; the SDK's `client.users` |
| `test_configuration_profile_log.py` *(part of the default run, not opt-in: it changes the deployment's active profile for a few seconds, to a copy holding the same configuration)* | a temporary Admin, created with a permanent password and no invitation message, signs in with SRP and, through the GraphQL API, copies the active profile, activates the copy, activates the original again and deletes the copy; `listConfigurationProfiles` reports the copy's activation (`ActivatedBy`, `ActivatedAt`) and the profile log's newest entries (the activation, then the reactivation and the deletion) naming the Admin's email address. The copy holds the same configuration as the profile it replaces; the original is reactivated, the copy deleted and the Admin removed afterwards (needs `pycognito`) | the configuration resolver's activate and delete paths and the store's profile log |
| `test_minimised_content_preset.py` *(about five minutes, three model calls)* | the `minimised-content` Managed profile holds every value its preset sets, **Meeting Assistant › Leave out sensitive personal information** on among them; the default and Managed profiles hold the `minimised-content` summary profile, every section carrying the rule; *model-dependent* (marker `model_dependent`): a synthetic meeting started with that profile, in which a participant names a health condition and its treatment as the reason for an action item, is summarized with its sections and the summary names neither (a failure prints the sections). Changes no deployment-wide setting; removes its meeting, transcript items and files | the configuration seeder's Managed profiles and shipped summary profiles; the summarizer's profile selection; the model following the profile's instruction |
| `test_assistant_profile.py` *(opt-in, `LMA_TEST_ASSISTANT_PROFILE=1`)* | with the Meeting Assistant section changed for the run and put back afterwards: the profile's assistant instructions shape an answer; under Selected tools, an installed MCP server flagged off for in-meeting requests is not offered to a meeting-chat request and is to the owner's (read from the assistant's log); the MCP server library export holds no credential, re-importing it changes no server, and an imported server is created waiting for its credentials (its probe row removed afterwards). Needs an installed, active MCP server for the per-server check | the profile's assistant instructions and tool selection; the MCP server library export and import |
| `test_assistant_skills.py` *(opt-in, `LMA_TEST_ASSISTANT_SKILLS=1`)* | creates a probe skill with `client.skills` (deleted afterwards) and, with the Meeting Assistant section changed for the run and put back afterwards: an answer to a question its description matches follows its instructions, which the assistant has to load; under Selected tools with the skills switch on, the skill flagged off for in-meeting requests is not offered to a meeting-chat request and is to the owner's (read from the assistant's `Skills: offered=` log line); the skills shipped with LMA, with no per-skill entries, are not offered to a meeting-chat request while the probe skill is, and are offered to the owner's; the probe skill's library entry, imported back, is found unchanged and not written | the meeting assistant's skills: progressive disclosure, the per-skill selection, the default skills' Participant use default, and the skill library export and import |
| `test_default_skills.py` | read-only: the five default skills the configuration seeder stores are listed by the skills API as shipped with LMA, and one's instructions read back. It expects the stack's default skills as the seeder left them: on a stack where an Admin deleted, renamed or replaced one, it fails by design | the default skills' seeding (`configuration_seeder/skill_seeder.py`), the seeder's access to the skills table |
| `test_mcp_api_key_logging.py` *(needs a Cognito test user)* | generates an MCP API key as the test user, calls the API-key MCP endpoint with it (`x-api-key` and `Authorization: Bearer`) and with an unknown key, revokes it; the authorizer log names the matched key by its stored prefix and holds neither key; the answers to the accepted and the unknown key carry the endpoint's security headers | what the MCP API key path writes to CloudWatch Logs |
| `test_response_headers.py` | read-only, no credentials: the web UI's Content-Security-Policy (scripts from its own origin, no whole-scheme sources, and `connect-src` admitting this stack's transcriber, REST and realtime API hosts and regional services but not another Region's; `img-src` admitting the recordings bucket in both presigned URL forms and no other bucket or host), its other security headers and `Server: CloudFront`, the chat frame served with the same policy, API Gateway's refusal of a keyless MCP call carrying the endpoint's security headers, and the WebSocket transcriber's refusal of a tokenless request carrying its request limit headers | `SecurityHeadersPolicy` on the distribution; the MCP API's gateway responses; the transcriber's per-client request limit |
| `test_web_app_origin_access.py` | read-only: the web UI distribution's S3 origins use origin access control and no origin access identity, the web app bucket policy allows the CloudFront service principal for this stack's distribution only, and both the web UI and a missing key are served (`index.html`) through it | `WebAppBucketPolicy` and the distribution's origins (#1420) |
| `test_web_ui_notices.py` | read-only, seconds, no credentials: the web UI serves `THIRD-PARTY-LICENSES.txt` next to `index.html` (the notice file itself, not the `index.html` answered for a missing key), starting with its header and naming elkjs, dompurify and @novnc/novnc with the licence each is used under | the web UI build's notice file (`lma-ai-stack/source/ui/scripts/third-party-notices.js`) and its deployment with the bundle |
| `test_embed_origins.py` | read-only, seconds: the web UI build project's `VITE_ALLOWED_EMBED_ORIGINS` equals the stack's `AllowedEmbedOrigins`, and, when that parameter is set, the entry script the web UI serves holds its value (skipped when it is empty); no embed is driven in a browser | embeds exchanging messages only with the deployment's listed origins |
| `test_meeting_export.py` *(needs a Cognito test user, about a dozen model calls)* | a synthetic meeting started with the `discovery-session` summary profile and a checklist, with a short conversation and a chat link, is summarised at its end with that profile's sections and structured action items whose owners were named in it; `get_meeting_export` matches `docs/schemas/meeting-export-v1.schema.json` (participants, links, summary, action items, `include`); `list_summary_profiles` lists the shipped profiles, `update_meeting_metadata` sets and refuses a profile, `regenerate_meeting_summary` with `healthcare` writes that profile and clears the action items; Download > Meeting export (.json) gives one JSON file linked for 600 seconds; a meeting with more than 6 MB of transcript is answered with a link of at most ten minutes (opt-in with `LMA_TEST_LARGE_EXPORT=1`, which the scheduled `nightly_integ_tests` job sets); after the transcript deletion function runs, the export leaves the transcript out; a spoken consent reply put through the call data stream and recorded with its transcript line by the backend role (an assumed role; skipped otherwise) gives that speaker's `speakerId` and `granted` in `get_meeting_consent` and the export, a reply under another name or typed in the chat is not linked, a rename keeps it, and after transcript deletion the link is kept without a speaker; lines carrying a platform participant id and a chat reply linked by that id give that speaker's `speakerId` and `granted`, a reply with an id no line of that speaker carries is not linked, neither answer holds the id, and transcript deletion removes it from the consent record; another user's meeting is refused. Set `LMA_TEST_MEETING_EXPORT_OUT` to keep the export. Touches only its own meetings and revokes its key | summary profiles, the summariser's structured action items, the meeting archive function's export, the MCP export, consent and profile tools, consent replies linked to their speaker |
| `test_mcp_meeting_tools.py` *(needs a Cognito test user)* | creates a synthetic meeting owned by the test user; a read-scope key is offered only read tools and refused `push_meeting_guidance` and `delete_meeting` with nothing changed; with a read-write key, `get_meeting_transcript` (`format: json`) returns each segment once across its `nextToken` pages, pushed guidance is returned by `list_meeting_guidance` and, as a `guidance` notification, by `list_meeting_notifications`, the agenda, context, checklist (an item status set as the user's survives a replace), labels and audience are written and read back, `list_meetings` finds the meeting only when all its labels match, consent reads `off`, `share_meeting` adds and removes, `get_meeting_record` returns a recording link signed for 3600 seconds that downloads, and `delete_meeting` changes nothing without `confirm` and with it deletes the meeting and its guidance; Virtual Participants scheduled two days ahead (one with meeting preparation) are changed with `update_scheduled_meeting` and cancelled with `end_virtual_participant`, the second call changing nothing; touches only that meeting and revokes each key | the hosted MCP server's key scopes and meeting tools |
| `test_meeting_notifications.py` *(needs a Cognito test user)* | creates a synthetic meeting owned by a synthetic user and publishes to it over IAM with `lma_notifications.publish_meeting_notification`; the test user is refused before the meeting is shared with them, reads both earlier notifications once it is shared through the meeting controls function, and is refused again after the share is removed; a second publish with the same DedupKey updates the first; the test user's dismissals and mutes are kept (an every-meeting mute is put back); the 121st publish in a minute is refused; the transcript deletion function removes the guidance only, and deleting the meeting removes every notification row; over the realtime WebSocket API, with the web UI's own subscription for the meeting and for every meeting, a publish reaches the test user on the shared meeting and on a second meeting the test user owns; where Playwright's Chromium is installed, the web UI signed in as the test user raises the top navigation's count for a publish while the meeting list is open, and, for the owned meeting's first notification once its page is opened by a change of route, adds the Notifications drawer with a badge on its trigger without opening it, and the opened drawer shows it; touches only those two meetings | meeting notifications: access from the meeting's current sharing, live delivery to the web UI, dedup, the rate limit and retention |
| `test_guidance_research.py` | sends the deployed meeting assistant function live guidance research requests (`action: guidance_research`) for synthetic CallIds, with fact checks and lookups left off for the deployment: a request with no source calls no model; a claim whose transcript lines tell the model what to report is not reported that way and cites only sources a tool returned; at most five candidates and the tool-call cap; the sources offered are those the stack has; a run is billed as *GuidanceResearch*; past meetings are offered only when the meeting's owner and everyone it is shared with can all read one (two synthetic meetings of a throwaway owner, shared by writing SharedWith on their rows). Removes its metering records and meetings. About two minutes. (`test_live_guidance.py` also checks that, with the shipped settings, a guided meeting gets no fact check or lookup, no research and no *GuidanceResearch* record.) | live guidance research: read-only tools, quoted data, caps, metering |
| `test_guidance_checks.py` *(opt-in, `LMA_TEST_GUIDANCE_CHECKS=1`; needs a Cognito test user)* | with **Fact checks** and **Lookups** on in the active profile for the run (cap of four claims and terms) and put back afterwards, after the five-minute cache: a synthetic meeting with planted public claims, a term asked about, a true claim, an opinion, a plan and a spoken instruction gets candidates researched within the cap and billed as *GuidanceResearch*; nothing is checked from the opinion, the plan or the instruction; every published item quotes the meeting and cites a source; after the meeting's END, nothing is left waiting and every candidate not researched is logged with a reason, and each research run is counted on the deployment's research runs per day row; with web search on the stack, a planted false claim is published with a link. About ten minutes | fact checks and lookups end to end |
| `test_vocabulary_suggestions.py` *(opt-in, `LMA_TEST_VOCABULARY_SUGGESTIONS=1`)* | a throwaway Admin and User (permanent passwords, no invitation message) and a throwaway en-US Amazon Transcribe custom vocabulary; a synthetic ended meeting whose final segments keep writing Kubernetes as "cube and eighties" is read by the deployed vocabulary suggestions function with the operator's `on-demand` trigger (one model call, whatever the setting says); with **Amazon Transcribe › Custom vocabulary** set to the throwaway vocabulary in the active profile for the run (a temporary Custom profile on a Managed one; put back afterwards), *model-dependent*: the Admin's `listVocabularySuggestions` names it as the configured vocabulary and holds a pending Kubernetes suggestion from the meeting; `acceptVocabularySuggestions` reports it added, Amazon Transcribe rebuilds the vocabulary to READY with the phrase beside the row it was created with, and the suggestion is no longer pending; any other suggestion only this meeting made is rejected and remembered as a digest only (a suggestion other meetings also made is left undecided, and the test is skipped if Kubernetes is one); the User is refused all three operations at the field. Several minutes, mostly Amazon Transcribe building the vocabulary twice; a meeting that starts on the stack during the run is transcribed with the throwaway vocabulary. Skipped on a deployment that identifies the language or whose language is not en-US. The users, the meeting, the vocabulary and its file, and the run's own suggestions and rejections are removed afterwards, and a pending suggestion the meeting added to is put back as it was | vocabulary suggestions end to end: the pass, the accept path's vocabulary file and update, and the Admin-only fields |
| `test_guidance_defaults.py` *(needs a Cognito test user)* | sends the synthetic kit's `open_items` meeting (two actions without an owner, one without a date, an unanswered question, three agenda items never reached) at twice real time to a meeting with live guidance on, no checklist and no playbook, owned by the test user: `meetingGuidanceStatus` names the default checks (`ChecksFrom: default`) before any run and a run's time after one; no item is of a type outside the default checks; *model-dependent*: at least one item is about an action without an owner or date, an open question or an agenda item not reached. Prints the items. About five minutes, a few model calls; removes its meeting | live guidance without a playbook: the default checks, the run's calibration for gaps, and the status the meeting page reads |
| `test_guidance_after_meeting.py` *(needs a Cognito test user)* | sends the synthetic kit's `wrap_up_gaps` meeting (clean until its last three turns, which leave an action without an owner, one without a date and two agenda items not reached) at twice real time to a meeting with live guidance on and no playbook, owned by the test user, and ends it right after its last segment: every card raised after the END carries `phase:after-meeting`, none raised during the meeting does, no card after the meeting repeats one from during it, and the final pass counts as one run; *model-dependent*: at least one card after the meeting is about one of the last minute's gaps. Prints every card with its phase. About four minutes, a few model calls; removes its meeting | live guidance's final pass at a meeting's end |
| `test_guidance_next_question.py` *(needs a Cognito test user)* | starts the synthetic kit's `solution_review` meeting (a point about where the customer's data must be kept raised and passed over, the budget question put to an engineer who says it is not his to answer) with live guidance on, applies the shipped Customer discovery playbook, which names `next_best_question`, and sends it at twice real time: `meetingGuidanceStatus` names the check; at most one next best question card is shown at a time (the others withdrawn); every such card starts with the question and whom to ask, gives a confidence, and the card still shown has Copy question; none puts the budget question to the engineer; *model-dependent*: at least one next best question card. Prints the cards. About five minutes, a few model calls; removes its meeting and the playbook's whiteboards | the next best question check: the playbook turning it on, one card at a time, the card's shape |
| `test_live_guidance.py` *(needs a Cognito test user)* | creates two synthetic meetings owned by the test user with the recorded 8-item checklist (one item set by a user) and sends both the recorded transcript in two waves 100 seconds apart: the meeting with `GuidanceEnabled: true` gets at least one run, a summary on its state row and a *LiveGuidance* metering record, an item marked covered or partial by the assistant with evidence from its own segments, guidance of source `live-guidance` that cites a checklist item, and a digest (`requestMeetingDigest` as the test user); the user-set item is unchanged; the control meeting with `GuidanceEnabled: false` gets no state row, no metering and no guidance. Prints the guidance produced. Takes about five minutes, makes a few model calls, and touches only those meetings | live guidance: off by default per meeting, the checklist update path, publishing, the digest and metering |
| `test_meeting_whiteboards.py` *(needs a Cognito test user)* | creates two synthetic meetings owned by the test user and sends both a recorded planning conversation in three waves 200 seconds apart: the meeting with `WhiteboardsEnabled: true` gets the default whiteboard made and filled by the assistant and a *MeetingWhiteboards* metering record; a change from a stale version is refused; the Decisions panel the test user rewrites between the first and second runs is unchanged by the second run and stays the user's; versions carry their source; a read key is offered only the two read tools and a read-write key all four; `get_meeting_whiteboard` with `ifNewerThan` answers `notModified`; the export holds the whiteboards; the transcript deletion removes every whiteboard row. The control meeting with `WhiteboardsEnabled: false` gets a whiteboard made by hand, no state row and no metering, and a Project plan (Gantt chart) whiteboard that starts with its three panels and takes a Gantt chart in its Plan panel, with a diagram style that fetches anything refused. Prints what the whiteboards held. Takes about twelve minutes, makes a few model calls, and touches only those meetings | meeting whiteboards: manual boards, the assistant's runs, user edits win, versions, MCP, the export and deletion with the transcript |
| `test_assistant_whiteboards.py` *(needs a Cognito test user; about three minutes, four meeting assistant answers)* | creates a synthetic meeting owned by the test user with the recorded planning conversation, plus a spoken line and a meeting chat message that ask the assistant to write into the whiteboards, and asks the meeting assistant four questions the way the meeting page's chat does (the hosted MCP server's `ask_meeting_assistant`, read-write key; each ask returns within API Gateway's limit, and an answer still being written is fetched with `get_meeting_assistant_answer`): a summary, after which the meeting still has no whiteboard and nothing the injected lines asked for appears; a comparison whiteboard of the pricing options, made by the test user, its table filled; a Gantt chart of the launch plan (a `gantt` diagram with `dateFormat`); and a question added to an Open questions panel of the comparison whiteboard, the table kept. Prints what the whiteboards held. Touches only that meeting | the meeting assistant's whiteboard tools: making, filling and changing whiteboards on request, and meeting content treated as data |
| `test_meeting_playbooks.py` | with a throwaway User owning synthetic meetings, a second User and a Participant (all deleted afterwards): the six shipped playbooks are seeded as shipped skills with their whiteboards; applying Requirements and risks makes its requirements, gaps and threat model whiteboards with their panels, each the assistant's; `meetingPlaybookOptions` suggests Sprint planning for a sprint planning title and nothing for a weekly sync, with a cost estimate; the owner's `applyMeetingPlaybook` makes the playbook's whiteboards with their templates, turns live guidance and the whiteboard updates on, records only the checks it names and lists its quick actions; the other User and the Participant are refused, the Participant the options too; switching with `DeleteWhiteboards` removes the untouched whiteboards and removing puts the switches back; on a meeting with the whiteboards' assistant on, applying a playbook deletes the assistant's default whiteboard nobody wrote on and keeps one the owner wrote on (both made by invoking the whiteboards function as the assistant's run does); a START naming a playbook (as a Virtual Participant's does) gets it applied, one naming a deleted playbook gets a note and none, and `none` applies nothing; a VP scheduled a day ahead stores its playbook and an edit changes it (cancelled after); a change sent with an earlier `ExpectedPlaybookUpdatedAt` is refused with a message naming who changed the playbook, and changes nothing, and the same change based on the current one is made; a second playbook over the meeting's whiteboard cap lists each whiteboard it did not make in `Shortfalls`, and one applied in full lists none; before that apply the options name the same whiteboards in `WhiteboardsNotMade` (and none in `WhiteboardsNotMadeOnSwitch`); with the owner's display name set (cleared afterwards), `LastChange.By` and a refused change name them by it, not their address. Opt-in (`LMA_TEST_PLAYBOOK_DEFAULT=1`, changes the active profile's Meeting playbooks setting for the run and restores it; under a minute, as `config_readers.py` has the call event processor read its settings afresh, or about six with `LMA_TEST_REFRESH_CONFIG_READERS=0`): the profile's default playbook applies to a new meeting. No model call | meeting playbooks: the seeder, the playbook resolver and its access rule, the call event processor's start hook, the VP row |
| `test_guidance_timing.py` *(opt-in, `LMA_TEST_GUIDANCE_TIMING=1`; about four minutes, about three model calls)* | a synthetic meeting with live guidance on and a four-item agenda of a minute each (planned length 4 min, 60% at 2:24) discusses its first topic at real pace for about 70 s and then goes silent: a run has made the `gm-` schedule for 2:24 before the point, and an `uncovered_topic` item is published by 3:15 with nothing said meanwhile, and any "started" time it gives for the first topic is 0:00. The meeting is ended and its rows removed | the analyzer's runs at points of the planned length and their one-time schedules (`live_guidance_analyzer/index.py` `schedule_next_milestone`, `pure.py` `crossed_milestone`, `agenda_slots`, `time_line`) |
| `test_laptop_layout.py` *(opt-in, `LMA_TEST_LAPTOP_LAYOUT=1`; needs a Cognito test user and Playwright's Chromium; about two minutes; no model call)* | starts a synthetic meeting owned by the test user with an agenda, a checklist and 24 transcript lines, and opens its page in headless Chromium at 1280x800, 1366x768 and 1440x900: the side navigation starts closed; the agenda and checklist are one line with their progress and next item; the newest transcript line is wholly in the window without the page being scrolled; the page's cumulative layout shift while it loads is at most 0.05; the speakers are filtered with one multiselect. At 1440x900 the agenda opened from the line, and the side navigation opened, are both still open after a reload, and both are put back. Removes the meeting | the meeting page's layout on a laptop (`CallPanel.jsx`, `LivePreparationStrip.jsx`, `MeetingHeader.jsx`, `use-page-navigation.js`) |
| `test_meeting_page_roles.py` *(opt-in, `LMA_TEST_MEETING_PAGE_ROLES=1`; needs Playwright's Chromium; about three minutes; no model call)* | creates three throwaway users (the owner and a second User, and a Participant) and a synthetic meeting in progress owned by the first, with an agenda, and drives its page in headless Chromium: as the owner, the Share dialog says what sharing gives, adds an address on Enter, shares with an address still typed on Submit, and closes with the header saying what the share did; the user it is shared with is offered Download and **Copy link to this meeting** but neither Share nor **Delete meeting**; the Participant's link to the meeting's own page (`#/calls/<id>`) opens their page of it; **Skip to main content** is the first Tab stop and moves the focus into the main region; `/` puts the focus in the assistant's question box (on a stack with the assistant); **Theme › Dark** in the user menu is applied and still applied after a reload, and **Theme › System** follows the browser again; the owner's first visit, on the meeting's page, shows no welcome message there and the meeting list shows it next; while the meeting is live its agenda is a part of the one line above the transcript; after the END the meeting opens on **Summary** for the owner and the Participant, with the agenda there and none on the Transcript tab. Removes the meeting and the users | the header's actions by role (`MeetingHeader.jsx`), the share dialog (`meeting-controls.js`), the Participant's routes (`ParticipantRoutes.jsx`), the skip link and the theme (`call-analytics-top-navigation/`, `use-theme-mode.js`), the `/` shortcut (`assistant-shortcut.js`), the default tab (`meeting-tabs.js`, `use-meeting-tab.js`), the welcome message (`use-notifications.js`), the agenda's place by meeting state (`CallPanel.jsx`) |
| `test_live_panel.py` *(opt-in, `LMA_TEST_LIVE_PANEL=1`; needs a Cognito test user and Playwright's Chromium; about two minutes; at most one run of the whiteboards' assistant)* | applies the Retrospective playbook to a synthetic meeting in progress owned by the test user, publishes a guidance item and a `meeting` notification with the stack's publisher, and drives its page in headless Chromium: the Live panel is open with the playbook, the whiteboards being updated and **Guidance on** in its status line; the guidance card is in the panel and not in the Notifications drawer, which holds the `meeting` notification; a warning published while the page is open comes first, marked New, and the drawer does not open by itself; the playbook's quick actions are the first buttons of the chat frame's row at the composer, and the panel has no quick-action row of its own; **Ask the assistant** attaches the card to the next question; Dismiss removes it; the Live tab is marked while the assistant keeps the whiteboards up to date; the chat frame turns dark with the page; the status line's **Guidance on** opens the switch and **Mute it for me on this meeting** in place without changing the tab, and Escape closes it with the focus back on the part and the panel still open; the playbook part offers the owner **Change** and **Remove**; the Live tab holds the Meeting playbook, Live guidance and the whiteboards in that order, the Summary tab neither panel, and a `?tab=whiteboards` link opens the Live tab; at 1000 pixels the panel opened over the tabs starts below their row, and at 800 pixels, scrolled, the row of tabs stays below the top navigation and the panel below the row. Removes the meeting | the Live panel (`live-panel/`, `CallPanel.jsx`, `MeetingAssistantPanel.jsx`) and its status-line controls (`StatusControls.jsx`), the Live tab (`meeting-tabs.js`), the split of notifications between the panel and the drawer (`notification-views.js`), the chat frame's theme and quick actions (`strands-chat.js`) |
| `test_whiteboard_diagram_subset.py` *(needs a Cognito test user; about a minute, no model call)* | makes a Process diagram whiteboard by hand on a synthetic meeting owned by the test user, with the assistant's updates off: a flowchart in the subset is stored, and each diagram with a node, edge or actor metadata block (`A@{ … }`, Mermaid's picture and icon shapes among them) or a sequence diagram's actor `properties` is refused by `updateMeetingWhiteboard`, leaving the whiteboard's version unchanged. Touches only that meeting | the whiteboard rules' Mermaid subset (`lma_whiteboards/rules.py`) as the deployed API applies it |
| `test_whiteboard_panel_append.py` | a throwaway User's synthetic meeting with a whiteboard made by hand: six `updateMeetingWhiteboard` requests with `AppendToPanel` "Pinned answers", all from the version it was made at, sent at the same moment from six threads → one Pinned answers panel holding every text once (any refused by the write rate, none by a version conflict), the version up by one per text; a later "From guidance" addition makes a panel of that title. No model call; meeting and user removed | the server-side addition by panel title (`append_panels` and its retry in `meeting_whiteboards/index.py`) |
| `test_whiteboard_links.py` *(opt-in, `LMA_TEST_WHITEBOARD_LINKS=1`; needs a Cognito test user and Playwright's Chromium; about two minutes, no model call)* | publishes a guidance item to a synthetic meeting owned by the test user (`push_meeting_guidance`, read-write key) and drives its page in headless Chromium: the guidance card in the Live panel has **Ask the assistant** and **Add to whiteboard**; Ask the assistant shows the card above the assistant's composer; Add to whiteboard makes a whiteboard whose "From guidance" panel holds the card's title and text, the test user's; **Open whiteboard** shows it on the Live tab, where the panel has **Ask the assistant about**. Touches only that meeting | the meeting page's links between guidance, the assistant chat and whiteboards |

`test_vp_live_join` is marked `live` and **skipped** unless `--vp-meeting-id`
(`MEETING_ID=`) is provided.

`test_kds_pipeline_creates_meeting` puts a synthetic `START` event on the
CallDataStream (empty AccessToken → the processor uses `AgentId` as Owner, the
documented Virtual-Participant service-call path) and polls the EventSourcing
DynamoDB table for the resulting call record, then deletes it. It is the
guard for the processor's writes through the LMA API (`createCall` and the
segment writes, in process): if they fail, meetings never appear in the UI. The probe is reusable standalone:
`AWS_PROFILE=default python integ-tests/kds_pipeline_probe.py <stack-name>`.

## Notes

- `/health/check` is the **ALB target-group** health path and is deliberately
  NOT routed through the public CloudFront distribution (which only forwards
  `/api/v1/ws`), so it can't be probed over the internet. The transcriber health
  test therefore asserts on ALB **target health** (via `elbv2`), not an HTTP GET.
- The default run is **idempotent and self-cleaning**: the VP registry test ends
  every row it creates in a `finally` block, and every meeting a test makes is
  deleted through `meeting_cleanup.delete_meeting`, the product's own delete
  (record, list entry, transcript, files). At the end of the session conftest.py
  checks that no meeting the run made left an entry in the meetings list without
  its record, removes any such entry, and fails the run if it found one
  (`LMA_INTEG_LIST_CHECK=0` turns the check off).
- These are intentionally dependency-light (stdlib `urllib` + `boto3`/`lma_sdk`),
  so they add no new packages to the repo.
- For the manual/observational Zoom checklist (active-speaker, chat commands,
  DOM selectors), see `docs/dependency-upgrade-validation-runbook.md`.
- To drive a realistic meeting into a stack by hand (sprint planning, an
  architecture review, an incident review and others, through Kinesis or as real
  audio over the WebSocket), use the synthetic meeting kit in
  [`scripts/synthetic_meetings/`](../scripts/synthetic_meetings/README.md).
  `test_synthetic_meeting_kit.py` is its live check.

## Voice enrollment consent lifecycle

`test_voice_enrollment_consent_lifecycle` grants consent, enrolls a voice from
Polly-synthesised speech, and withdraws — then reads DynamoDB to check what was
actually stored, because the stored records are what the consent terms promise.
It exists as an integration test rather than more unit tests precisely because
no amount of review can establish that a consent row lands in the table, that a
MicroVM really computes a voiceprint from real audio, or that a withdrawal
really destroys it.

Requires `LMA_TEST_USERNAME` / `LMA_TEST_PASSWORD` like the streaming probe, and
a stack with `EnableVoiceEnrollment=true` **and** the ASR MicroVM engine deployed
(`EnableMicrovmAsr=true`, the default, in a Region with AWS Lambda MicroVMs) —
enrolling needs that engine, because that is what computes speaker
embeddings. It skips cleanly on a deployment without the feature, which is the
default. Self-cleaning: it withdraws at the end, which deletes the voiceprint it
created.

## Desktop video key frames

`test_desktop_video.py` streams a short narrated slideshow into the stack the
way the desktop capture app does, and checks that the transcriber keeps one key
frame per slide. It is opt-in, because it takes about two minutes and calls
Polly and Bedrock:

```bash
.venv/bin/pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user \
    make integ-tests STACK=lma-integtest1 LMA_TEST_DESKTOP_VIDEO=1

# Only this file:
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user LMA_TEST_DESKTOP_VIDEO=1 \
    .venv/bin/python -m pytest integ-tests/test_desktop_video.py --stack-name lma-integtest1 -s
```

`desktop_video_probe.py` builds the media and does the streaming:

- **Slides.** Five 1920 × 1080 slides with large, distinct text, rendered with
  Pillow, each held eight seconds. Polly (Matthew, neural) narrates each one on
  the left (meeting) channel; the microphone channel is silent. The last slide,
  "Launch codename: BLUE HERON / Ship date: March 14", is never spoken, so an
  answer that quotes it can only come from the stored picture.
- **Encoding.** As `VideoCapture.swift` and `VideoCapture.cs` encode: H.264 Main
  at 5 fps and about 1.5 Mbit/s, a key frame every two seconds, as a fragmented
  MP4 (init segment, then one `moof`/`mdat` fragment per two seconds). The ffmpeg
  is `LMA_TEST_FFMPEG`, else `ffmpeg` on PATH, else the one `imageio-ffmpeg`
  bundles; it needs libx264.
- **Streaming.** The narration goes over the Stream Audio/Video socket in real time,
  as `ws_stream_probe.py` sends it. Half a second in, a second socket to the
  same endpoint, with the same token, sends `START_VIDEO` with
  `videoTimeOffsetMs: 1000`, then each fragment when the app's encoder would
  have finished it (the init segment with the first), then `END_VIDEO`, as
  `VideoSocket.swift` and `VideoSocket.cs` do. The audio `END` follows.

What it asserts:

| Test | Asserts |
|------|---------|
| `test_desktop_video_streams_alongside_audio` | both sockets stayed open until their end events, every fragment was sent, and the meeting has transcript segments |
| `test_desktop_video_keeps_one_key_frame_per_slide` | exactly five `kf#<CallId>` items, all `Source=DESKTOP_CAPTURE`, timestamps strictly increasing and each within 2.5 s of its slide's start on the transcript's clock (1, 9, 17, 25 and 33 s with the current narration), each with a `VideoOffset` |
| `test_desktop_video_key_frame_images_are_stored` | both JPEGs of every frame exist in the recordings bucket, under `lma-video-keyframes/<meeting>/` |
| `test_assistant_reads_the_last_slide` | invokes `STRANDS-<stack>-MeetingAssist` with "What did the last slide say?" and expects "heron" in the answer. Skips, even with the flag, when the deployed function's package has no `meeting_frames.py`: the shared-screen tool comes with pull request #891, which is not merged yet |

With the flag set, a missing dependency, ffmpeg or test user fails the run
rather than skipping. Without it the four tests are reported as skipped,
including under `make integ-tests-nightly`, because they carry the
`optional_feature` marker. Zero key frames usually means the transcriber image
predates desktop key frames or the stack has `EnableVideoRecording=false`.
`--media-only` (below) prints the key frame times of the generated video, which
are where the slides should land, offset by one second.

The meeting (`desktop-video-probe-<UTC time>`) is not deleted: it expires with
the deployment's transcript retention, and its Shared screen strip can be
looked at on the meeting page. To build only the media, for a look at the slides
and the fragment sizes, without a stack:
`AWS_PROFILE=default python integ-tests/desktop_video_probe.py --region us-west-2 --media-only /tmp/slides`
(this calls Polly).

## Browser video

`test_browser_video.py` streams the same slideshow as the Stream Audio/Video
page and the browser extension send screen video: the same second connection
as the desktop app, with the START's `clientType` naming the client
(`browser_video_probe.py`). It is opt-in, because it takes about eight minutes,
calls Polly, and changes two deployment-wide settings for the run:

```bash
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user \
    make integ-tests STACK=lma-integtest1 LMA_TEST_BROWSER_VIDEO=1
```

It turns **Meeting Recording › Record screen video from streaming clients** on
and Meeting Consent off, and later to opt-in and notify, on the active profile
(in a temporary Custom copy of it when the active profile is read-only, as
`test_meeting_consent.py` does), and puts both sections back afterwards. It
needs a stack with `EnableVideoRecording=true`; on one without it the first
fixture fails, saying so. The two continued-meeting tests call `reopenMeeting`
through the SDK, which accepts an assumed role, and skip with an IAM user's
keys. The meetings (`browser-video-probe-<leg>-<UTC time>`) are not deleted;
they expire with the deployment's retention.

The browser clients' own capture is covered separately: `test_stream_page_video.py`
(opt-in, `LMA_TEST_STREAM_PAGE_VIDEO=1`) signs in to the web UI in Chromium under a
display (`xvfb-run -a` on a machine without one), switches on **Also record
screen video** on the Stream Audio/Video page, and streams a canvas slideshow tab
through the page's own getDisplayMedia and MediaRecorder for 60 seconds
(`stream_page_probe.py`). It needs `playwright` from `requirements-video.txt` and
`python -m playwright install chromium`.

The page's audio-only path has its own test, `test_stream_page_audio.py`
(opt-in, `LMA_TEST_STREAM_PAGE_AUDIO=1`, with the same Chromium, display and
`requirements-video.txt` needs). It signs in as a throwaway user from
`scripts/ux_test_session.py` (deleted afterwards), shares a local stand-in
meeting tab that plays one channel of a recorded call while Chromium's fake
microphone plays the other, leaves screen video off, and streams for about 30
seconds. It turns **Meeting Recording › Record meeting audio** on for the run
and sets the Meeting Consent mode, first off and then Notify, on the active
profile (in a temporary Custom copy when the active profile is read-only), and
puts both sections back afterwards:

```bash
AWS_PROFILE=default xvfb-run -a \
    make integ-tests STACK=lma-integtest1 LMA_TEST_STREAM_PAGE_AUDIO=1
```

The meetings are deleted afterwards unless `LMA_TEST_KEEP_MEETING=1`.

## Transcript deletion after the summary

`test_transcript_deletion.py` checks that a meeting's transcript is deleted once
it is summarized (see [Transcript and Recording Deletion After the Summary](../docs/transcript-deletion.md)).
It is opt-in: while it runs, it sets the deployment's Retention › "Delete the
transcript after the summary" to Immediately, so **every meeting that ends on
the stack in that time has its transcript deleted**. It streams one meeting,
waits for its summary (up to five minutes), and checks the segments, the
transcript file's versions, the meeting record's deletion fields and the
scheduled sweep. The setting is saved first and put back in the module's
teardown.

```bash
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user LMA_TEST_TRANSCRIPT_DELETION=1 \
    .venv/bin/python -m pytest integ-tests/test_transcript_deletion.py --stack-name lma-integtest1 -s
```

## Recording deletion after the summary

`test_recording_deletion.py` checks that a meeting's audio and video recordings
are deleted once it is summarized, and that its key frames are kept (see the
same page). It is opt-in: while it runs, it sets the deployment's Retention ›
"Delete the recordings after the summary" to Immediately, so **every meeting
summarized on the stack in that time has its recordings deleted**, and turns
Meeting Recording's audio and screen video on if they are off. It streams one
meeting with audio and a slideshow as screen video, as
`test_desktop_video.py` does (so it needs ffmpeg, the packages in
`requirements-video.txt` and `EnableVideoRecording=true`), waits for its
summary, and checks that no version of its recordings is left in the bucket,
including one stored after the deletion ran, that the meeting record links to
none and records the deletion, and that the key frames, their images, the
summary and (while its own setting is off) the transcript are kept. Both
settings are saved first and put back in the module's teardown.

```bash
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user LMA_TEST_RECORDING_DELETION=1 \
    .venv/bin/python -m pytest integ-tests/test_recording_deletion.py --stack-name lma-integtest1 -s
```

## A meeting archive (Download > Everything)

`test_meeting_archive.py` writes a synthetic meeting of its own (a meeting
record with a summary, one transcript segment and one key frame with its
picture), asks for its archive with `prepareMeetingArchive`, reads
`getMeetingArchive` until it is ready, downloads the ZIP through the signed link
and checks its files and `README.md` manifest. It does this for an Everything
archive and, for a second synthetic meeting, a Key frames archive, which holds
only the key frame and `README.md`. Two more tests check what removes an
archive at once. One builds a Key frames archive and then invokes the transcript
deletion function as a Retention schedule does (`Trigger: scheduled`, which
deletes whatever the setting says, so no setting is changed), and checks that
no version is left in the meeting's `lma-meeting-archives/` folder. The other
puts a status object in place for a meeting that has no record, invokes the
archive function's build for it, and checks that the build removed it. It
deletes the meetings' items, the key frames and the archives afterwards. It is
opt-in, and needs an assumed role, which the LMA API treats as the backend, and
permission to invoke the two functions.

```bash
AWS_PROFILE=default LMA_TEST_MEETING_ARCHIVE=1 \
    .venv/bin/python -m pytest integ-tests/test_meeting_archive.py --stack-name lma-integtest1 -s
```

## The meeting pack and Email participants

`test_meeting_pack.py` makes a synthetic meeting owned by the Cognito test user,
with a participant list, a summary, two key frames with JPEG pictures and a
whiteboard holding a flowchart, a table and a task list. In headless Chromium,
signed in as the test user, it opens **Download › Meeting pack (PDF files)…**,
checks every file is ticked and shows its size, and downloads the .zip: three
PDF files, the slides with a page per key frame and the whiteboards with the
flowchart drawn. It downloads **Whiteboards (PDF)** alone, then saves an email
draft from **Download › Email participants…** and reads it with Python's `email`
package (`X-Unsent: 1`, both participants in To:, the summary as text and HTML,
the three PDFs attached). A second meeting, named mostly in Japanese and long
enough that its file names are folded, gets the same draft, whose attachment
names Python's `email` parser reads back as the files' names from both the RFC
2231 form (continued over numbered sections) and the RFC 2047 encoded words.
Everything it wrote is removed afterwards. It needs
`requirements-video.txt` (playwright, Pillow) and Chromium;
`LMA_TEST_MEETING_PACK_OUT=<dir>` keeps the screenshots and files.

```bash
AWS_PROFILE=default LMA_TEST_MEETING_PACK=1 LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user \
    .venv/bin/python -m pytest integ-tests/test_meeting_pack.py --stack-name lma-integtest1 -s
```

## A Virtual Participant in a Google Meet meeting

`test_meet_end_to_end.py` starts a scripted guest in a real Google Meet meeting
(`scripts/meeting_guest`) and sends a Virtual Participant to it; the guest then
speaks a short two-voice conversation and sends a chat message with a marker.
It passes when the speech and the message reach the meeting's transcript.
About ten minutes; it calls Amazon Polly, Amazon Transcribe and Bedrock.

It needs `LMA_TEST_MEET_URL`, the link of a meeting with open access that
admits guests with nobody hosting it (see
[Scheduled Integration Tests](../docs/scheduled-integration-tests.md#optional-a-google-meet-meeting)).
Without it the test skips. It also skips when Google Meet has not let a guest
in after three guest tasks or ten minutes in all, whichever comes first (each
task is waited for at most five minutes, and a task whose wait the ten minutes
cut short counts as not admitted). A guest that never reaches Meet's page within
a full five-minute wait, or whose task ends on its own, fails it.

```bash
AWS_PROFILE=default LMA_TEST_MEET_URL=https://meet.google.com/abc-defg-hij \
    .venv/bin/python -m pytest integ-tests/test_meet_end_to_end.py --stack-name lma-integtest1 -s
```

## A Virtual Participant in a live meeting, with nobody else there

`test_vp_live_meeting.py` needs no scripted guest. It launches a Virtual
Participant with `client.vp.create`, the path `lma vp create` uses, into a real
meeting that nobody else attends, and runs two tests with one VP each. In both,
the VP must be admitted, start transcribing (`ACTIVE`), and get a meeting record
`c#<CallId>`. In the first, the VP is left alone and must leave by itself once its
five-minute wait for a first attendee is over, as `COMPLETED` with the
`attendees-left` or (Zoom's participants-pane poll) `participants-watchdog` trigger.
In the second, the test ends it with
`endVirtualParticipant` and the row must carry the test's end reason. Under
`VPLaunchType` `FARGATE` or `EC2` it must be `COMPLETED`; under `MICROVM` it may be
`ENDED`. Both tests then require the meeting record to reach `ENDED`. It takes
about five minutes.

It cannot see what the VP posts in the chat, because the VP keeps its own messages
out of its transcript, and there is no speech to transcribe. The guest test above
covers both. Every VP it starts is ended in a `finally`.

It is opt-in with `LMA_TEST_VP_LIVE_MEETING=1`, and reads the meeting from the
Secrets Manager secret `lma/integ-tests/live-meeting`, or the one
`LMA_TEST_LIVE_MEETING_SECRET_ID` names. The secret holds a bare Google Meet link,
or JSON such as `{"url": "https://meet.google.com/abc-defg-hij"}` or
`{"platform": "ZOOM", "meeting_id": "...", "password": "..."}`. Without the flag
it skips, including under `make integ-tests-nightly`, because it carries the
`external_meeting` marker. With the flag set, a missing or malformed secret, a VP
that does not join, and a VP that does not leave are failures. The meeting's
settings, for Google Meet and for the Zoom and Teams alternatives, are in
[Scheduled Integration Tests](../docs/scheduled-integration-tests.md#optional-a-virtual-participant-in-a-live-meeting).

```bash
AWS_PROFILE=default LMA_TEST_VP_LIVE_MEETING=1 \
    .venv/bin/python -m pytest integ-tests/test_vp_live_meeting.py --stack-name lma-integtest1 -s
```

Its gate, its reading of the secret and its pass/fail rules are unit-tested in
`test_ci_plumbing.py` (`make test-integ-plumbing`), with no AWS.

## Meeting consent on the Stream Audio path

`test_meeting_consent.py` checks how the WebSocket transcriber gates a streamed
meeting on its [consent](../docs/meeting-consent.md) step. It is opt-in: it
changes the deployment's Meeting Consent setting while it runs, takes about
three minutes, and calls Amazon Transcribe and Bedrock.

```bash
.venv/bin/pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user \
    make integ-tests STACK=lma-integtest1 LMA_TEST_CONSENT=1

# Only this file:
AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user LMA_TEST_CONSENT=1 \
    .venv/bin/python -m pytest integ-tests/test_meeting_consent.py --stack-name lma-integtest1 -s
```

Only Pillow is needed from `requirements-video.txt`, to draw the evidence
image; the ffmpeg it also installs is not used.

**The setting.** The test first asks the transcriber for its consent settings
(`CONSENT_SETTINGS`) and fails, without changing anything, if it gets no
answer. It then saves the active configuration profile's `meeting_consent`
section, and writes the section through the `lma_config` configuration store
with the caller's AWS credentials. That is the store and the profile the
Configuration page saves into, so each change appears in the configuration
history, by `integ-tests/test_meeting_consent.py`. The page's own save is open
only to the Admin group, which the test user is not in. After each write the
test waits until the transcriber reports the new mode. In the module's
teardown, whether the tests passed or not, it puts the section back exactly as
saved, or removes it again if the profile had none, and keeps any other section
saved in the meantime. Only a killed process skips that teardown; then restore
the section on the Configuration page, or from its history. The test's writes
are not checked against a concurrent edit of the Meeting Consent section
itself: an Admin's change to that section during the run is overwritten, and
the teardown then puts back the value saved before the run, so the change is
lost (it remains in the configuration history). Run it against a test stack.

**The meetings.** Each is streamed as `ws_stream_probe.py` streams, from the
same WAV fixture, at real-time pace, with a `consent` step in `START`
(`docs/websocket-streaming-api.md`, section 6.1.5):

| Test | Setting | Asserts |
|------|---------|---------|
| `test_opt_in_meeting_without_confirmation_is_refused` | `opt_in`, `owner_attests` | a `START` whose step is not confirmed is answered with `CONSENT_STATE` `CONSENT_NOT_CONFIRMED`, `captureAllowed: false`, and the connection is closed with 1008 |
| `test_refused_opt_in_meeting_captures_nothing` | the same | 20 seconds later the call has no meeting row and no transcript segments |
| `test_attested_opt_in_meeting_is_transcribed` | the same | with the step confirmed (method `verbal`) the server reports `granted`, keeps the connection open, and the meeting has transcript segments |
| `test_attested_opt_in_meeting_records_the_attestation` | the same | the meeting's `Consent` record is `opt_in` / `owner_attests`, `granted`, with an attestation by the meeting's owner (the test user) by `verbal`, and the notice posted on channel `voice` with the text sent |
| `test_attested_opt_in_meeting_stores_the_evidence_image` | the same | the synthetic chat screenshot sent straight after `START` is the record's one evidence entry, and is stored as a JPEG under `lma-consent-evidence/<meeting>/` in the recordings bucket |
| `test_attested_opt_in_meeting_evidence_is_checked` | the same | within two minutes the entry has a stored vision-model check with a verdict, a model id and a time. Any verdict passes; this asserts that the check ran |
| `test_objection_closes_the_connection` | `notify` | `CONSENT_OBJECTION` 18 seconds into a 36-second stream is answered with `OBJECTION_RECEIVED`, `captureAllowed: false`, and the server closes the connection within ten seconds, before the client's `END` |
| `test_objection_stops_the_transcript` | the same | the meeting has segments from before the objection, the count is the same 20 and 40 seconds afterwards, and no segment ends more than four seconds after it |
| `test_objection_is_recorded_and_ends_the_meeting` | the same | the record is `objected`, with `CaptureAllowed` false and one objection, by the name sent; the meeting's status is `ENDED` |

With the flag set, a missing dependency, a missing test user, a stack without
the consent resolver, or a transcriber that does not answer `CONSENT_SETTINGS`
fails the run rather than skipping. Without the flag the tests are reported as
skipped, including under `make integ-tests-nightly`, because they carry the
`optional_feature` marker. A missing check in the last opt-in test usually means
the evidence check model (**Evidence check model** in the Meeting Consent
settings, Amazon Nova Lite by default) is not enabled in Bedrock; the image is
then kept unchecked, as documented.

The meetings (`consent-probe-<refused|granted|objected>-<UTC time>`) are not
deleted: they expire with the deployment's retention, and the two that were
created can be opened on the meeting page to see their Consent section. The
refused one is never created.

To see what a deployment answers without changing anything (the active
profile, the resolved `meeting_consent` section and the transcriber's
`CONSENT_SETTINGS` answer):
`AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user python integ-tests/meeting_consent_probe.py lma-integtest1 --region us-west-2`
