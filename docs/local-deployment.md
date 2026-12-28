---
title: "Local Deployment"
---

# Local Deployment: LMA on your computer, in one step

The local deployment runs Live Meeting Assistant on your own computer, in Docker, for
one user. You do not deploy a CloudFormation stack and you do not need an AWS account
for transcription: speech is transcribed on your machine by LMA's own speech
recognition engine. If you have AWS credentials, the meeting assistant and the
end-of-meeting summary use Amazon Bedrock with them.

```bash
git clone https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant.git
cd amazon-transcribe-live-meeting-assistant
make local-up          # or ./lma-local up
```

When it is ready it prints the address, `http://127.0.0.1:8787`, and the password of the
local user, `admin`. Open the address, sign in, open **Stream Audio/Video**, start
streaming, and the transcript appears in the meeting page as you speak.

This is a different thing from [Local Mode](local-mode.md), which runs only the LMA API
on your machine against the AWS Emulator, for developing the API and the web UI.

## What you need

- **Docker** with the Compose plugin, version 2.24 or later: Docker Desktop on macOS (Apple silicon or Intel),
  or Docker Engine with `docker compose` on Linux. On Windows, use Docker Desktop with
  WSL 2 and run the commands in a WSL shell (`./lma-local` is a POSIX shell script);
  Windows has not been tested yet. Give Docker at least
  4 GB of memory and 10 GB of disk.
- **git** and **make** (on macOS both come with the Xcode command line tools, which
  `git` asks to install the first time it runs). `./lma-local` itself needs only a
  POSIX shell and Docker; `make local-smoke` also uses `curl`, which macOS and most
  Linux distributions include.
- **Optional: AWS credentials**, for the meeting assistant and summaries (Amazon
  Bedrock), or for Amazon Transcribe in place of the local speech engine. See
  [AWS credentials](#aws-credentials).

The first `make local-up` builds four images and takes several minutes (about ten on a
recent laptop; most of it is the transcriber's media tools and the web UI). Later starts
take seconds. The images are built on your machine for its own architecture,
`linux/amd64` or `linux/arm64`.

## Commands

| Command | What it does |
|---|---|
| `make local-up` / `./lma-local up` | Build what changed, start everything, wait until it answers, print the address and password |
| `make local-down` / `./lma-local down` | Stop it; meetings, settings and the password are kept |
| `make local-reset` / `./lma-local reset` | Stop it and delete its data: meetings, transcripts, settings, password and signing key |
| `make local-password` / `./lma-local password` | Print the sign-in password |
| `./lma-local status` | The containers and the server's health |
| `./lma-local logs [service]` | Recent logs (`lma`, `transcriber`, `asr`, `dynamodb`) |
| `./lma-local settings` | The `LMA_LOCAL_*` settings it starts with, from your shell and `.lma-local/config.env` |
| `make local-smoke` / `./lma-local smoke` | Stream a test recording through it and check the result (see [Tests](#tests)) |

## Settings

Set these in your shell before `./lma-local up`, or as `NAME=value` lines in
`.lma-local/config.env` in the repository (that directory is never committed).
When a variable is set in both places, the value in your shell is used, so
`LMA_LOCAL_PORT=9000 ./lma-local up` overrides a port in the file for that run.
`./lma-local settings` prints the settings it will start with.

| Variable | Default | Meaning |
|---|---|---|
| `LMA_LOCAL_PORT` | `8787` | The web UI's port on `127.0.0.1` |
| `LMA_LOCAL_TRANSCRIBER_PORT` | `8081` | The WebSocket transcriber's port on `127.0.0.1` |
| `LMA_LOCAL_SPEECH` | `asr` | `asr`: the local speech engine. `transcribe`: Amazon Transcribe, with your AWS credentials |
| `LMA_LOCAL_AWS` | `auto` | `on`, `off`, or `auto` (on when AWS credentials are found) |
| `LMA_LOCAL_AWS_REGION` | `us-east-1` | The Region for Amazon Bedrock and Amazon Transcribe |
| `LMA_LOCAL_ASR_BUNDLE` | `fastconformer-titanet-small` | The speech model bundle, an id in `lma-asr-microvm-stack/source/catalog.json` |
| `LMA_LOCAL_ASR_THREADS` | `4` | CPU threads for the speech engine |
| `LMA_LOCAL_PASSWORD` | generated | A sign-in password of your choice, 8 characters or more |

## What runs

| Container | Image | What it is |
|---|---|---|
| `lma` | built from `local-deployment/lma/Dockerfile` | The web UI, the local sign-in, the LMA API and its realtime WebSocket, and the stack's functions |
| `transcriber` | built from `lma-websocket-transcriber-stack/source/app` | The same WebSocket transcriber a stack runs on AWS Fargate |
| `asr` | built from `local-deployment/asr/Dockerfile` | LMA's streaming speech recognition and diarization server ([MicroVM ASR](microvm-asr.md)) |
| `dynamodb` | DynamoDB Local | The tables: meetings, transcripts, configuration |

The browser connects to two ports, both on `127.0.0.1`: the web UI and API, and the
transcriber, which the **Stream Audio** page streams to. Meeting audio goes from the
transcriber to the speech engine, and its transcript segments are handed to the call
event processor, which writes them through the LMA API and publishes them to the
browser over the realtime WebSocket, as on a stack.

The `lma` container runs the code a stack deploys, from the same source tree: the API's
authorizer, dispatcher and realtime handler, the call event processor, the resolver
functions, the meeting assistant and its orchestrator, and the summary. Each function
runs in a process of its own, with the environment its CloudFormation template gives it.
What a stack does with AWS services, the local deployment does in that container:

- **Amazon Kinesis** (the call data stream): a queue in the server that hands the
  records to the call event processor in order, in the event shape Lambda uses.
- **AWS Lambda** invocations between functions: the server runs the named function.
- **Amazon DynamoDB**: DynamoDB Local, kept in a Docker volume.
- **Amazon S3**: the few documents the functions write (the transcript and summary
  documents) are files in the server's data volume.
- **Amazon Cognito**: the [local user](#sign-in).
- **AWS Secrets Manager**: a key generated on first start, kept in the data volume.

On first start the server creates the tables and seeds the configuration with the
shipped defaults, with two changes for a local deployment: meetings are transcribed by
the local speech engine (unless `LMA_LOCAL_SPEECH=transcribe`), and audio is not
recorded.

## Sign-in

A local deployment has one user, `admin`, an Admin. Its password is generated on first
start and kept in the server's data volume, readable by the server only;
`./lma-local password` prints it. Set `LMA_LOCAL_PASSWORD` to choose your own. Five
wrong passwords in a row pause sign-in for 30 seconds.

Sign-in returns tokens with the same claims as Amazon Cognito's, signed with a key the
server generates on first start. The API checks them exactly as a stack's API checks
Cognito's, and the transcriber checks them against that key's public half. They last an
hour and are renewed while you stay signed in, for up to a week or until the server
restarts. The UI says **(local)** in its title bar while signed in to a local deployment.

`./lma-local reset` deletes the password and the key with the data.

## AWS credentials

With `LMA_LOCAL_AWS=on` (or `auto` and credentials found), `./lma-local` gives the `lma`
container your credentials: `~/.aws`, mounted read-only, and `AWS_PROFILE` or the
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` variables if they
are set in your shell. For an IAM Identity Center profile, run `aws sso login` first.

The server sends only Amazon Bedrock requests to AWS, and the credential lookups they
need: AWS STS `AssumeRole` and `AssumeRoleWithWebIdentity`, and IAM Identity Center
`GetRoleCredentials` and `CreateToken`, no other operation of those services. Every other AWS call the functions make is
answered by the server or refused with `NotAvailableLocally` before it is signed, so a
local deployment never reads or changes resources in your account. The server's own calls to the
tables use fixed local credentials, never yours.

What uses Amazon Bedrock, and is billed to your account at its prices:

- the meeting assistant, from the meeting page's assistant panel or the wake phrase;
- the end-of-meeting summary, and speaker naming at the end of a meeting.

The models are the shipped defaults (see the [Configuration Guide](configuration-guide.md)); change them
on the **Configuration** page. Your account needs access to them in
`LMA_LOCAL_AWS_REGION`.

With `LMA_LOCAL_SPEECH=transcribe`, the transcriber also gets your credentials and
streams meeting audio to Amazon Transcribe instead of the local engine. In that mode the
transcriber uses them for every call it makes, including its calls to the local tables
and to the server's stream endpoint; those stay on your machine, but they are signed
with your credentials.

Without credentials everything except the assistant and summaries works: the
transcript, the meeting list and pages, configuration, and sharing settings.

## Speech engines

The default engine is LMA's own speech recognition server, the one a stack runs on Lambda
MicroVMs, built as an ordinary container. The default bundle,
`fastconformer-titanet-small`, is small (about 150 MB of models) and runs on a laptop's
CPU: streaming English transcription with live partial text, and speaker separation
within a channel when you tick **Identify separate speakers** on the Stream Audio page.
The models are downloaded from their publishers when the image is built and checked
against the SHA-256 the catalog records. Larger, more accurate bundles are in
`lma-asr-microvm-stack/source/catalog.json`; choose one with `LMA_LOCAL_ASR_BUNDLE` (the
next `up` builds it) and give Docker the memory it lists. Only English is transcribed
with the default bundle; for other languages use a multilingual bundle or Amazon
Transcribe.

## Where the data is

In three Docker volumes of the `lma-local` Compose project: `tables` (DynamoDB Local),
`state` (the password, the signing key, the pagination key and the summary documents)
and `public` (the signing key's public half, for the transcriber). They survive
`./lma-local down` and Docker restarts; `./lma-local reset` deletes them.

The repository's `.lma-local/` directory holds only your `config.env`, if you made
one. Your AWS credentials are not copied into it: `~/.aws` is mounted read-only, and
`AWS_PROFILE` and the `AWS_*` key variables are passed from your shell to the
container when it starts.

## How it is kept on this machine

- The two published ports are published on `127.0.0.1` only. The speech engine,
  DynamoDB Local and the server's internal stream endpoint are reached only on the
  deployment's own Docker network and publish nothing.
  `scripts/local/test_local_deployment.py` checks the compose files for both.
- The server answers only requests that name it as `127.0.0.1:<port>` or
  `localhost:<port>`, and only browser requests from that origin.
- Inside its container the server listens on all of the container's addresses, which is
  what a published port reaches; it refuses to do so outside a container.
- The server does not run as root, and the credentials mount is read-only.

To use it from another computer, forward the ports over SSH
(`ssh -L 8787:127.0.0.1:8787 -L 8081:127.0.0.1:8081 <host>`) rather than publishing
them more widely.

## What it does not do

These need a stack, or are not yet available locally:

- **Virtual Participant**: no meeting bot joins meetings. Stream Audio, from your browser,
  is the way to bring a meeting in.
- **More than one user**, sharing between users, and user management. There is one Admin.
- **Recording**: meeting audio and screen video are not recorded, so there is no playback.
- **Scheduled and event-driven features**: scheduled Virtual Participants, follow-up
  schedules, meeting event notifications to Amazon EventBridge.
- **Amazon CloudFront and AWS WAF**, custom domains, and the embeddable pages.
- **Upload Audio**, the Chrome extension and the desktop capture apps.
- **Translation** in the meeting page, sentiment analysis, knowledge bases, web search
  and MCP servers for the assistant, meeting consent capture, and voice enrollment.
- **Windows** has not been tested yet. The setup uses nothing specific to macOS or Linux,
  so WSL 2 with Docker Desktop is expected to work.

## Tests

`make local-smoke` starts the deployment if it is not running, then, on the deployment's
own network:

1. signs in as `admin` and checks that a wrong password is refused;
2. subscribes to the meeting's transcript over the realtime WebSocket;
3. streams 40 seconds of a two-speaker recording
   (`utilities/load-simulator/lma_load/fixtures/stereo-demo-call.wav`) through the
   transcriber, as Stream Audio does;
4. requires final transcript segments to arrive over the realtime WebSocket and the
   meeting to be readable through the API;
5. with Amazon Bedrock on, asks the meeting assistant a question and requires an answer,
   then requires the end-of-meeting summary.

`make local-smoke` then fetches the web UI from the host with `curl`, which checks
the port as it is published on `127.0.0.1`. `./lma-local smoke` runs the same test
without that last step.

The unit tests of the server, its sign-in, its stream, its process model and the compose
files are in `scripts/local/test_local_deployment.py` (`make test-local-mode`; no Docker
and no AWS). The GitHub workflow **Local deployment** runs the smoke test on Linux x86_64
and Linux arm64.

## Troubleshooting

- **`Docker is not running`**: start Docker Desktop and run the command again.
- **A port is already in use**: set `LMA_LOCAL_PORT` or `LMA_LOCAL_TRANSCRIBER_PORT`.
- **The assistant answers with an error**: check `./lma-local logs lma` for the Amazon
  Bedrock error. The usual causes are expired credentials (`aws sso login`, then
  `./lma-local up`) and a model your account cannot use in `LMA_LOCAL_AWS_REGION`.
- **No transcript**: check `./lma-local logs transcriber asr`. The speech engine needs a
  minute after its first start; `./lma-local status` shows when it is healthy.
- **Start again from nothing**: `./lma-local reset`, then `./lma-local up`.
