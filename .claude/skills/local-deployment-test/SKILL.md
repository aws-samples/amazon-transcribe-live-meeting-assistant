---
name: local-deployment-test
description: "Use for 'test the local deployment', 'run the local deployment tests' or 'test LMA on my Mac': check the prerequisites, run the local deployment's unit tests and smoke tests with Amazon Bedrock on (make test-local-mode, ./lma-local up, smoke, vp-smoke, vp-consent-check), connect this Claude Code session to the local MCP server and exercise its tools, guide the user through the manual tests (a real Zoom, Teams or Meet meeting with the Virtual Participant and consent, the web UI, the AI features), and write a results file to paste back. macOS and Linux; Windows with WSL 2 is untested."
---

# Testing the local deployment

The local deployment (`docs/local-deployment.md`) runs all of LMA on one computer in
Docker, for one user: `./lma-local up` builds five images (the server `lma`, the
WebSocket `transcriber`, the speech engine `asr`, the Virtual Participant `vp`, and
DynamoDB Local) and serves the web UI, the API and the MCP server on
`http://127.0.0.1:8787`. The AI features use Amazon Bedrock with the user's own AWS
credentials.

This skill is for a Claude Code session on the user's own computer, most often a Mac
with Apple silicon and Docker Desktop. It has five parts, run in order:

1. [Prerequisites](#1-prerequisites): checked by you, with commands.
2. [Automated tests](#2-automated-tests): the unit tests and the CI smoke steps, run
   by you, with Amazon Bedrock on.
3. [MCP](#3-the-mcp-server-from-this-session): you create an MCP API key, connect a
   Claude Code client to the local MCP server and call its tools on a meeting you
   streamed.
4. [Manual tests](#4-manual-tests-with-the-user): what needs a person, a browser and
   a real meeting. You guide the user one step at a time and record what they report.
5. [Results](#5-the-results-file): one file, with every check as pass, fail or
   skipped, which the user pastes back.

What CI already covers, so you know what this adds: the GitHub workflow **Local
deployment** runs `make local-compose-check`, `./lma-local up`, `make local-smoke`,
`./lma-local vp-smoke --platform TEAMS` and `./lma-local vp-consent-check` on Linux
x86_64 and arm64 with `LMA_LOCAL_AWS=off` (no AI features), on pull requests (and
nightly once its scheduled start is on the default branch). The GitLab job `local_deployment_nightly` runs the same steps with Amazon
Bedrock on, on Linux x86_64 in AWS CodeBuild, nightly. Neither runs macOS, Docker
Desktop, Windows, a browser, a real meeting or an MCP client other than the smoke
test's own; those are what this skill is for.

## Ground rules

- **Work from the repository root** of the checkout under test, on the branch the user
  names (`git status` and `git log -1 --oneline` go in the results file).
- **Record as you go.** After each check, add its line to the results file (see
  [5](#5-the-results-file)) before starting the next, so a stopped session still leaves
  a usable report.
- **Keep secrets out of the results and the conversation.** Never write AWS account
  IDs, access keys, session tokens, a Bedrock API key, the sign-in password or an MCP
  API key into the results file, a commit or a message. Keep the MCP key in
  `.lma-local/` (never committed, see `.gitignore`), read it from there in commands,
  and do not echo it. `./lma-local up` prints the password; that is expected, but do
  not copy it anywhere.
- **Costs.** Each `up` sends two very small Amazon Bedrock requests (the AWS check).
  `./lma-local smoke` with Bedrock on costs a few cents. A real meeting with the AI
  features costs a few cents more. Nothing else is billed: the deployment makes no
  other AWS call.
- **Long commands** (`up` the first time takes about ten minutes; `smoke` several):
  run them with a timeout (`timeout 45m` on Linux; on macOS `gtimeout` if coreutils is
  installed, otherwise run them in the background and check back), and capture the
  output to a file under `.lma-local/logs/` so you can quote the failing lines.
- **Leave it as you found it** at the end: ask the user whether to keep the deployment
  running; otherwise `./lma-local down` (keeps data) or `./lma-local reset`.

### A second deployment on the same machine

When the user already runs a local deployment from another checkout (or you are
dry-running this skill next to one), use a separate Compose project, image tag and
ports for every command in this skill, exported once in the shell you run them in:

```bash
export COMPOSE_PROJECT_NAME=lma-skilltest LMA_LOCAL_IMAGE_TAG=skilltest \
       LMA_LOCAL_PORT=8797 LMA_LOCAL_TRANSCRIBER_PORT=8091
```

Any free pair of ports will do; check them with P7 first. Then the containers are
`lma-skilltest-<service>-1`, the images `lma-local-<name>:skilltest`
(the speech engine's image is tagged with its bundle and shared), the volumes are the
project's own, and every URL below uses port 8797 instead of 8787. `./lma-local reset`
then deletes only that project's data. Write the four values into the results file.

## 1. Prerequisites

Run each check, compare with the requirement, and record it. A failed requirement
stops the run until the user fixes it; tell them exactly what to change.

| ID | Check | Command | Requirement |
|---|---|---|---|
| P1 | Platform | `uname -s -m`; macOS: `sw_vers -productVersion` and `sysctl -n machdep.cpu.brand_string` | Record it. `Darwin arm64` is Apple silicon |
| P2 | Docker running | `docker info --format '{{.ServerVersion}} {{.OperatingSystem}} {{.Architecture}}'` | Answers. Docker Desktop on macOS says `Docker Desktop` |
| P3 | Compose version | `docker compose version --short` | 2.24 or later |
| P4 | Docker memory | `docker info --format '{{.MemTotal}}'` (bytes) | At least 6 GiB (6442450944) with the Virtual Participant, 4 GiB without; add about 1.5 GiB per extra `LMA_LOCAL_VP_SLOTS` |
| P5 | Docker disk | Linux: `df -h "$(docker info --format '{{.DockerRootDir}}')"`; macOS: `docker system df`, then ask the user for Docker Desktop's **Settings > Resources > Disk usage limit** | At least 10 GB free for the images and build cache |
| P6 | Tools | `git --version`, `make --version`, `curl --version`, `python3 --version` | All present (macOS: the Xcode command line tools provide git and make) |
| P7 | Ports | macOS: `lsof -nP -iTCP:8787 -iTCP:8081 -sTCP:LISTEN`; Linux: `ss -ltn '( sport = :8787 or sport = :8081 )'` | Nothing listening, or set `LMA_LOCAL_PORT` / `LMA_LOCAL_TRANSCRIBER_PORT` |
| P8 | Amazon Bedrock access | see below | `./lma-local check-aws` passes |
| P9 | Claude Code CLI | `claude --version` | Present, for part 3 |

**Docker Desktop settings (macOS, Windows).** If P4 or P5 is short, the user changes
them in Docker Desktop: **Settings > Resources > Advanced** (Memory, and Disk usage
limit), then **Apply & restart**. With 16 GB or more in the Mac, 8 GB for Docker is
comfortable. Re-run P2 and P4 afterwards.

**Amazon Bedrock access (P8).** The local deployment needs one of:

- **AWS credentials** in the shell or `~/.aws`, for an account that may invoke Amazon
  Bedrock's two default models in `LMA_LOCAL_AWS_REGION` (`us-east-1` unless set). For
  an IAM Identity Center (SSO) profile: `aws sso login --profile <p>` and
  `export AWS_PROFILE=<p>`. A `credential_process` or an instance profile does not
  reach the container; export them first with
  `eval "$(aws configure export-credentials --format env)"`.
- **An Amazon Bedrock API key**, in `AWS_BEARER_TOKEN_BEDROCK`, only on a checkout
  that has the Bedrock API key change (pull request 1708, not yet on every branch):
  check with `./lma-local help | grep -c AWS_BEARER_TOKEN_BEDROCK` (1 or
  more means it does). A short-term key is bound to the Region it was made in, so make
  it in `LMA_LOCAL_AWS_REGION`. If the checkout does not support it, use credentials.

Then run `./lma-local check-aws` (it builds the server image the first time, a few
minutes). It must end with `Your AWS credentials can use Amazon Bedrock.` On failure it
prints what to do (the table in `docs/local-deployment.md#aws-credentials`); help the
user fix it and run it again. Optionally record two negative checks: with an SSO profile after `aws sso logout` it refuses and says to run
`aws sso login`; `AWS_PROFILE=no-such-profile ./lma-local check-aws` refuses and names
the profile.

## 2. Automated tests

Run these in order. For each, record pass or fail, the time it took, and on a failure
the last lines of its output and `./lma-local logs <service>` for the service the error
names.

| ID | Command | Pass when |
|---|---|---|
| A1 | `make setup-python setup-cli-dev` (once per checkout; a few minutes), then `make test-local-mode` | The pytest summary has no failures |
| A2 | `make local-compose-check` | Ends with `Local deployment compose files are valid!` |
| A3 | `time ./lma-local up` | Ends with `LMA is running on this machine only.` and a line `Speech: asr    Amazon Bedrock: on ...    Virtual Participant: on (1 at a time)` (a checkout with the Bedrock API key change adds `(AWS credentials)` or `(Amazon Bedrock API key)` after `on`). Record the time (first build: about ten minutes on a recent laptop) |
| A4 | `time ./lma-local up` again | Finishes in well under a minute (nothing to build) |
| A5 | `./lma-local status` | Five containers `Up` (`lma`, `transcriber`, `asr`, `vp`, `dynamodb`) and a health answer |
| A6 | `docker ps --format '{{.Names}} {{.Ports}}'` | Every published port starts `127.0.0.1:`; none is `0.0.0.0:` or `[::]:` |
| A7 | `docker image inspect lma-local-vp:${LMA_LOCAL_IMAGE_TAG:-latest} --format '{{.Architecture}}'` | `arm64` on Apple silicon, `amd64` on Intel and x86_64 Linux |
| A8 | `time ./lma-local smoke` | Ends with a JSON summary whose `"result"` is `"PASSED"`; its `checks` include the MCP client, `the meeting assistant answered`, `the meeting summary was generated` and `AI features: wake phrase, live guidance, whiteboards, agenda, speaker naming and summary` |
| A9 | `make local-smoke` | The same, then `The web UI answers on 127.0.0.1:<port>.` (the published port, from the host) |
| A10 | `./lma-local vp-smoke` (Teams) | `"ok": true`, statuses through `JOINING` to `ENDED`. Record `preJoinSeconds` |
| A11 | `./lma-local vp-smoke --platform ZOOM` | As A10 |
| A12 | `./lma-local vp-smoke --platform GOOGLE_MEET` | As A10 |
| A13 | `docker stats --no-stream` while A10 runs (a second terminal, or run A10 in the background) | Record the `vp` container's memory |
| A14 | `./lma-local vp-consent-check` | `"ok": true`, `Mode: notify`, `Status: granted`, one event `Pat Example: consent (chat)` and one evidence key |

Notes:

- **A8 skips its MCP step** if the local user already has an MCP API key ("the local user
  already has an MCP API key"). Run part 3 after A8, or revoke the key first.
- A meeting platform's own join page is outside this repository. If A10 to A12 fails
  once with a page that did not load, run it once more before calling it a failure,
  as CI does, and note both runs.
- `make test-local-mode` uses `.venv` when it exists, and the system `python3`
  otherwise, which on macOS with Homebrew's Python refuses to install packages; hence
  `make setup-python setup-cli-dev` first (as both CIs run it): `setup-python` alone
  makes the venv without pytest, and the tests then stop at `No module named pytest`.

### 2b. With an Amazon Bedrock API key instead of credentials (pull request 1708 only)

This section belongs to the Bedrock API key change (pull request 1708). Run it only
when the checkout has that change (P8: `./lma-local help` mentions
`AWS_BEARER_TOKEN_BEDROCK`) and the user wants it tested; on any other checkout record
K1 to K9 as skipped with the note "no Bedrock API key support in this checkout". It needs a **short-term** key (valid up to 12 hours), never a long-term one.
Do it in a separate shell, so the user's credentials are untouched, and do not print
the key.

| ID | Step | Pass when |
|---|---|---|
| K1 | The user makes a short-term key for `LMA_LOCAL_AWS_REGION` in the Amazon Bedrock console (**API keys > Generate short-term API key**) and exports it, or you make one from their credentials: `pip install aws-bedrock-token-generator`, then `export AWS_BEARER_TOKEN_BEDROCK=$(python3 -c 'from aws_bedrock_token_generator import provide_token; print(provide_token(region="us-east-1"))')` | `[ -n "$AWS_BEARER_TOKEN_BEDROCK" ]` |
| K2 | No credentials in that shell: `unset AWS_PROFILE AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN; mkdir -p /tmp/no-aws; export LMA_LOCAL_AWS_DIR=/tmp/no-aws` | — |
| K3 | `./lma-local check-aws` | `Amazon Bedrock API key found (AWS_BEARER_TOKEN_BEDROCK)`, two `Amazon Bedrock answered with <model>` lines and `Your Amazon Bedrock API key can use Amazon Bedrock.`; the key is not printed |
| K4 | `LMA_LOCAL_SPEECH=transcribe ./lma-local up` | Refuses: `LMA_LOCAL_SPEECH=transcribe needs AWS credentials` |
| K5 | `./lma-local up` | Ends with `Amazon Bedrock: on (Amazon Bedrock API key)` |
| K6 | `./lma-local smoke` | `"result": "PASSED"`, with `featuresUsingBedrock` listing AgendaDerivation, LiveGuidance, MeetingAssistant, MeetingWhiteboards, SpeakerNaming and Summary |
| K7 | `./lma-local logs lma \| grep -c bedrock-api-key-` | `0` |
| K8 | `AWS_BEARER_TOKEN_BEDROCK=x` as a line in `.lma-local/config.env`, then `./lma-local up` | Refuses and asks for the key in the shell. Remove the line again |
| K9 | Back in a shell with the user's credentials and the key still exported: `./lma-local up`; then `unset AWS_BEARER_TOKEN_BEDROCK` and `./lma-local up` | First `on (Amazon Bedrock API key)`, then `on (AWS credentials)` |

The user checks in the web UI that the meeting assistant answers while the key is in
use (record it as S4 with a note).

## 3. The MCP server, from this session

Goal: a Claude Code client connected to `http://127.0.0.1:<port>/mcp` with an MCP API
key, calling LMA's tools (`docs/mcp-tools-reference.md`) on the meetings A8 streamed.
Use the port from `./lma-local settings` (`LMA_LOCAL_PORT`, 8787 by default) in place of
8787 below.

**M-API-1. Create the key with the API** (as the MCP Servers page does), keeping the key
in a file only you and the user can read:

```bash
PORT=$(./lma-local settings | sed -n 's/^LMA_LOCAL_PORT=//p'); PORT=${PORT:-8787}
BASE="http://127.0.0.1:$PORT"
ID_TOKEN=$(PASSWORD="$(./lma-local password)" python3 -c '
import json, os, sys, urllib.request
req = urllib.request.Request(sys.argv[1] + "/local/sign-in", method="POST",
    data=json.dumps({"username": "admin", "password": os.environ["PASSWORD"]}).encode(),
    headers={"Content-Type": "application/json", "Origin": sys.argv[1]})
print(json.load(urllib.request.urlopen(req))["idToken"])' "$BASE")
umask 077
curl -fsS -X POST "$BASE/op/generateMCPApiKey" -H "Authorization: $ID_TOKEN" \
  -H "Origin: $BASE" -H 'Content-Type: application/json' \
  -d '{"arguments":{"scope":"read-write"}}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["keyValue"])' > .lma-local/mcp-key
test -s .lma-local/mcp-key && echo "MCP key saved in .lma-local/mcp-key"
```

`read-write` lets the checks below ask the meeting assistant and write a whiteboard;
use `"read"` when the user wants a read-only key. One key per user: if the call fails
because a key exists, list it with `/op/listMCPApiKeys` and revoke it with
`/op/revokeMCPApiKey` (`{"arguments":{"keyPrefix":"<prefix>"}}`), or on the web UI's
**MCP Servers** page, then try again. The ID token lasts an hour; sign in again if a
later call is refused with 401.

**M-API-2. The refusals**, with curl:

```bash
REQ='{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$BASE/mcp" -H 'Content-Type: application/json' -d "$REQ"            # 403: no key
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$BASE/mcp" -H 'Content-Type: application/json' \
  -H "x-api-key: $(cat .lma-local/mcp-key)" -H 'Origin: http://example.com' -d "$REQ"                                  # 403: another site's Origin
curl -s -X POST "$BASE/mcp" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H "x-api-key: $(cat .lma-local/mcp-key)" -d "$REQ" | head -c 300; echo                                              # a JSON-RPC result with tools
```

**M-API-3. Connect a Claude Code client and call the tools.** A server added to this
session's configuration is loaded only when a session starts, so exercise the tools
through a headless child session that loads the server from a file, and also add it
for the user's later sessions:

```bash
umask 077   # the file holds the key; again here in case this is a new shell
python3 - "$BASE" > .lma-local/mcp.json <<'EOF'
import json, sys
key = open(".lma-local/mcp-key").read().strip()
print(json.dumps({"mcpServers": {"lma-local": {
    "type": "http", "url": sys.argv[1] + "/mcp", "headers": {"x-api-key": key}}}}))
EOF
claude -p "Use the lma-local MCP server. 1) Call list_meetings and give the CallId of the most recent meeting whose transcript mentions Maria and Daniel (the smoke test's scripted meeting). 2) For that meeting call get_meeting_transcript, get_meeting_summary, list_meeting_whiteboards and get_meeting_whiteboard for the first whiteboard, get_meeting_agenda, get_meeting_cost and get_meeting_consent. 3) Call ask_meeting_assistant with the question 'What was decided about the launch date?'. Report, for each tool, OK or the error text, with one line of what it returned. Do not call any other write tool." \
  --mcp-config .lma-local/mcp.json --strict-mcp-config \
  --allowedTools "mcp__lma-local" --output-format text
```

Record each tool as its own check, M-T1 `list_meetings` to M-T9
`ask_meeting_assistant`. A tool passes when it answers without an error and its answer
fits the meeting: the transcript has the segments, the summary text exists, the
whiteboard has panels, the agenda has items, the cost lists Amazon Bedrock use, and the
assistant answers about the launch date. Note anything that looks wrong even when the
call succeeded, such as an empty whiteboard or a flag that contradicts another tool's
answer. If `claude -p` is not available, call the same tools
with curl (`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_meetings","arguments":{}}}`).

Then add the server for the user's own sessions, if they want it (ask first), with the
key from the file and not typed into the conversation:

```bash
claude mcp add --transport http --scope local lma-local "$BASE/mcp" \
  --header "x-api-key: $(cat .lma-local/mcp-key)"
claude mcp list | grep lma-local
```

Tell the user it is available in new Claude Code sessions (or after `/mcp` reconnects),
and that `claude mcp remove lma-local` removes it.

**M-API-4. Revoke the key** at the end of part 4, unless the user keeps the
`claude mcp add` entry: revoke it on the **MCP Servers** page (part 4, U7) or with
`/op/revokeMCPApiKey`, then the curl check of M-API-2 with the key answers 403.
Delete `.lma-local/mcp-key` and `.lma-local/mcp.json` when it is revoked.

## 4. Manual tests, with the user

These need the user's eyes, a browser and, for the Virtual Participant, a meeting they
host. Guide them **one step at a time**: say what to do and what they should see,
wait for their answer, record it (pass, fail, or skipped with why), and only then give
the next step. Ask for exact text when the step says to note it. If a step fails,
collect what the [Troubleshooting](#troubleshooting) line says to collect before moving
on. Ask at the start which of the sections they have time for and which meeting
platforms they can host on (Zoom, Microsoft Teams, Google Meet); mark the rest skipped.

### U. The web UI

| ID | Step | Expected |
|---|---|---|
| U1 | Open `http://127.0.0.1:8787` in Chrome (and Safari on macOS, if they have time) | A local sign-in page, not Amazon Cognito's |
| U2 | Sign in with a wrong password | Refused with an error message |
| U3 | Sign in as `admin` with the password from `./lma-local password` | Signed in; the title bar shows **(local)** |
| U4 | Open `http://localhost:8787` | Works the same way |
| U5 | The meetings list | Shows the meetings A8 created |
| U6 | Open **MCP Servers** | The **Hosted MCP Access** tab shows `MCP Server URL (API key auth)` = `http://127.0.0.1:8787/mcp` and no OAuth section; **External MCP Servers** is shown as not available |
| U7 | On that page, the key from part 3 | Listed with its prefix; **Revoke** removes it (then M-API-4's curl check answers 403) |
| U8 | **Configuration** page, **Meeting Consent** | Mode **Notify** |

### S. Stream Audio and the AI features in the UI

| ID | Step | Expected |
|---|---|---|
| S1 | **Stream Audio/Video**: allow the microphone; the consent notice appears; confirm it and start streaming; talk for a minute | The meeting's page shows transcript segments within a few seconds of speech (the first meeting after the first start can take a minute longer) |
| S2 | Note the delay, the accuracy and whether speakers are labelled | Recorded (the default model is a small CPU model; expect less accuracy than Amazon Transcribe) |
| S3 | A new stream with **Identify separate speakers** ticked; two people talk for at least six minutes, each saying their name early ("Hi, I'm ...") | Two speaker labels |
| S4 | Ask a question about the meeting in the assistant panel | An answer |
| S5 | Say "OK assistant, what have we decided so far?" | The answer appears in the transcript as the Meeting Assistant's |
| S6 | After about ten finished segments | The guidance panel is updated (it may say there is nothing to add) |
| S7 | The whiteboard | A **Decisions and open questions** whiteboard fills in as decisions are made |
| S8 | After five minutes | An agenda derived from what was said |
| S9 | Stop streaming | The meeting shows as ended; within a minute the summary appears |
| S10 | At the end | The speaker labels become the names said |
| S11 | Translation, sentiment, document search, meeting history, web search | Not available locally (expected); note how the UI says so |

### V. The Virtual Participant in a real meeting, with consent

Needs Docker memory of at least 6 GB (P4), a meeting the user hosts that lets a guest
join from a browser without signing in, and a second device or browser window as a
participant (a phone in the meeting app is enough). Repeat V1 to V15 for each platform
they can host on; record each with its platform (V1-ZOOM, V1-TEAMS, V1-MEET, ...).

| ID | Step | Expected |
|---|---|---|
| V1 | The user starts the meeting as host, with the lobby off or ready to admit a guest | Meeting running |
| V2 | In LMA: **Virtual Participant > Create**: a meeting name, the platform, the link (or Zoom number and passcode), the consent choice left at the default, **Join now** | The VP's page shows Initializing, Launching browser, Warming profile, Joining, then Joined / Active (admit it from the lobby if asked). Record the time from Join now to Active, and what the page shows where a stack shows the live view (no live view locally is expected) |
| V3 | The meeting chat | The VP posts, in order: its introduction (*"Hello. I am an AI Live Meeting Assistant (LMA). I was invited by admin to join this call. Type "LMA leave" in chat to remove me, ..."*); the consent notice (*"admin is using Live Meeting Assistant to record and transcribe this meeting (<name>). If you do not agree, say so, and recording and transcription will stop."*); and *"Type or say "LMA, I consent" or "LMA, I object"."* Ask for the exact text and whether anything was missing or split |
| V4 | Speak for a minute | The transcript appears on the meeting's page |
| V5 | From the participant: type `LMA, I consent` in the chat | — |
| V6 | The meeting page's **Consent** section | Mode **Notify**, status **Granted**, the notice with its time, a reply from the participant's display name with decision **Consent** and source **Chat**, and the status history (pending, then granted) |
| V7 | The evidence screenshots under the record | Each opens (served from `http://127.0.0.1:8787/local/objects/...`) and shows the chat with the notice and reply; with Bedrock on, a check verdict next to each |
| V8 | From the participant: type (or say) `LMA, I object` | The VP acknowledges the objection in the chat |
| V9 | Keep speaking | No new transcript lines appear |
| V10 | The **Consent** section | Status **Objected**, the objection as a reply with decision **Object**, a new status-history entry |
| V11 | Optional, opt-in: a second VP for the same meeting with consent mode **Opt-in** in the Create form | The notice is the consent request (*"admin would like to record and transcribe this meeting ... Nothing is recorded or transcribed until everyone has agreed."*); nothing is transcribed until the participant types `LMA, I consent`, then **Granted** and the transcript starts |
| V12 | Optional: in the chat, `LMA ask what has been decided?` | An answer in the chat (needs Bedrock) |
| V13 | **Leave** on the VP's page (or `LMA leave` in the chat) | The VP posts *"Live Meeting Assistant has left the room."* and leaves; status **Ended** (or Completed for `LMA leave`) |
| V14 | You run `./lma-local logs vp` and `docker inspect <project>-vp-1 --format '{{.RestartCount}}'` (project `lma-local` unless overridden) | The log shows `[local-launcher] job ...: VP exited`, then `waiting for a Virtual Participant launch`; the restart count went up by one |
| V15 | `docker stats --no-stream` while the VP is in the meeting | Record the `vp` memory (not measured in a real meeting before) |
| V16 | Optional: schedule a VP for a meeting five minutes ahead | It starts about two minutes before the time and joins |

### R. Stop, restart and reset

| ID | Step | Expected |
|---|---|---|
| R1 | `./lma-local down`, then `docker ps` | None of the project's containers |
| R2 | `./lma-local up` | Starts in seconds; the same password works; the meetings are still listed |
| R3 | `./lma-local reset`, then `./lma-local up` | A new password; the old one is refused; the meetings list is empty |

Only run R3 when the user agrees: it deletes their local meetings.

## 5. The results file

Write `.lma-local/test-results-<YYYY-MM-DD>.md` (`.lma-local/` is never committed), and
update it after every check. Its shape:

```markdown
# LMA local deployment test results, <date>

- Checkout: <branch> <short sha> (git status: clean | <n> changed files)
- Machine: <macOS 15.x / Linux distro>, <chip>, Docker <version> (<Docker Desktop | Engine>), Compose <version>, Docker memory <GiB>
- Settings: <./lma-local settings output, without the password>; AWS access: <SSO profile | keys | Bedrock API key> in <Region>
- Second deployment overrides: <none | COMPOSE_PROJECT_NAME=..., LMA_LOCAL_IMAGE_TAG=..., ports>

| ID | Check | Result | Time | Notes |
|---|---|---|---|---|
| P1 | Platform | pass | | Darwin arm64, macOS 15.2, Apple M3 |
| A3 | ./lma-local up (first) | pass | 9m 40s | |
| A10 | vp-smoke TEAMS | fail | 1m 05s | pre-join: no name input; second run passed |
| V3-ZOOM | VP chat messages | pass | | intro + notice + reply line, as expected |
| S11 | Features not available locally | skipped | | user had no time |

## Failures
<for each fail: the command or step, what was seen, and the last lines of the relevant log>

## Notes from the user
<what was confusing in the messages or docs/local-deployment.md, the transcript impression>
```

Results are `pass`, `fail` or `skipped` and nothing else; a skipped check says why in
its notes. Before showing the file, read it once for secrets (account IDs, keys,
tokens, passwords, MCP keys, meeting links with passcodes) and remove any. Then print
it in full in the conversation for the user to paste back, and say where it is.

## Platform notes

### macOS (Apple silicon or Intel), Docker Desktop

- The images are built for the Mac's own architecture (`linux/arm64` on Apple silicon;
  CloakBrowser's Chromium is native there), so nothing runs under emulation.
- Docker Desktop's memory and disk limits are in **Settings > Resources > Advanced**.
  The VP needs the 6 GB minimum; the VP container also gets 1 GB of shared memory,
  counted within it.
- Docker Desktop publishes the two ports on the Mac's own `127.0.0.1`; Safari and
  Chrome reach them directly.
- `timeout` is not part of macOS; use `gtimeout` from `brew install coreutils`, or run
  long commands in the background.
- `lsof` checks ports (P7); `ss` does not exist.
- For an IAM Identity Center profile, `aws sso login` must be run on the Mac when it
  expires; the AWS check then says so.

### Linux (x86_64 or arm64), Docker Engine

- Docker Engine with the Compose plugin (2.24 or later). The user running the commands
  must be able to use Docker without `sudo` (the `docker` group), or every command needs
  `sudo -E` so the AWS variables pass through.
- Memory is the host's: P4 reports the whole machine; check that enough of it is free
  (`free -g`).
- On an EC2 instance the instance profile's credentials do not reach the container:
  `eval "$(aws configure export-credentials --format env)"` first, and again when they
  expire (a few hours).
- To open the web UI from another computer, forward the ports over SSH
  (`ssh -L 8787:127.0.0.1:8787 -L 8081:127.0.0.1:8081 <host>`); never publish them
  more widely.

### Windows with WSL 2 and Docker Desktop (untested)

Nobody has run the local deployment on Windows yet, so treat every result as new and
say so in the results file. What is expected, from `docs/local-deployment.md#windows`:

- Run every command in a WSL 2 shell, in a clone made inside WSL (under `~/`), not under
  `/mnt/c` (line endings and build speed).
- `~/.aws` inside WSL is not `%USERPROFILE%\.aws`: set
  `LMA_LOCAL_AWS_DIR=/mnt/c/Users/<you>/.aws`, or run `aws configure sso` inside WSL.
- Docker Desktop's memory for WSL 2 is set in `%USERPROFILE%\.wslconfig` (`memory=8GB`)
  as well as in Docker Desktop; P4 shows what Docker got.
- The browser on Windows reaches `http://127.0.0.1:8787` as on macOS. Claude Code for
  part 3 runs inside WSL.
- There is no PowerShell launcher; `./lma-local` is a POSIX shell script.

## Troubleshooting

What to collect, and the usual causes (more in `docs/local-deployment.md#troubleshooting`):

- **`up` stops at the AWS check**: its own message says what to do; the usual causes are
  an expired SSO sign-in, a profile name that is not in `~/.aws/config`, or a model the
  account cannot invoke in the Region.
- **No transcript** (A8, S1, V4): `./lma-local logs transcriber asr`; the speech engine
  needs a minute after its first start (`./lma-local status` shows it healthy).
- **An AI feature missing** (A8, S4 to S10): `./lma-local logs lma`, searching for the
  Amazon Bedrock error; credentials that expired after `up` are the usual cause
  (refresh them, then `./lma-local up`).
- **The smoke test fails only on whiteboards** (`'missing': ['MeetingWhiteboards']`,
  `whiteboardPanelsWritten: []`): run `./lma-local logs lma | grep 'Whiteboards run failed'`
  and quote the traceback's last line. It was seen once on a Linux host, on a second
  smoke run, when the whiteboards function's calls to the API took over 30 seconds and
  hit a `TimeoutError`; record it as a failure with that line, and run `./lma-local smoke`
  once more to say whether it repeats.
- **The VP fails or never joins** (A10 to A12, V2): `./lma-local logs vp`, the VP page's
  last status and its detail line; a VP marked failed because its container stopped is
  usually short of memory (P4).
- **MCP refused** (part 3): 403 is a missing, revoked or mistyped key, or an `Origin`
  header; 421 is a URL that names the server other than `127.0.0.1` or `localhost`.
- **Start again from nothing**: `./lma-local reset`, then `./lma-local up` (ask first:
  it deletes the local meetings).
