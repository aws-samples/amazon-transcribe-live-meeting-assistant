---
title: "Local Deployment"
deployment: [local]
---

# Local Deployment: LMA on your computer, in one step

The local deployment runs Live Meeting Assistant on your own computer, in Docker, for
one user. You do not deploy a CloudFormation stack: speech is transcribed on your
machine by LMA's own speech recognition engine, and the AI features (the meeting
assistant, the summary, speaker naming, live guidance, whiteboards and the agenda)
use Amazon Bedrock with your own AWS credentials, or with an Amazon Bedrock API key
instead (see [Amazon Bedrock API key](#amazon-bedrock-api-key)), which it needs to
start. It also
serves LMA's MCP server on your machine, so AI agents running there can read and
work with your meetings.

```bash
git clone https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant.git
cd amazon-transcribe-live-meeting-assistant
make local-up          # or ./lma-local up
```

Before it starts, it checks that your AWS credentials (or your key) can call Amazon
Bedrock (see [AWS credentials](#aws-credentials)). When it is ready it prints the address,
`http://127.0.0.1:8787`, the password of the local user, `admin`, and the address of
the MCP server, `http://127.0.0.1:8787/mcp`. Open the address, sign in, open **Stream Audio/Video**, start
streaming, and the transcript appears in the meeting page as you speak. Or open
**Virtual Participant**, give it a Zoom, Teams or Google Meet meeting, and a meeting bot
joins it from your computer (see [Virtual Participant](#virtual-participant)).

## What you need

- **Docker** with the Compose plugin, version 2.24 or later: Docker Desktop on macOS (Apple silicon or Intel),
  or Docker Engine with `docker compose` on Linux. On Windows, use Docker Desktop with
  WSL 2 and run the commands in a WSL shell (`./lma-local` is a POSIX shell script);
  Windows has not been tested yet (see [Windows](#windows)). Give Docker at least
  4 GB of memory and 10 GB of disk without the Virtual Participant, and 6 GB with it
  (see [Memory](#memory)).
- **git** and **make** (on macOS both come with the Xcode command line tools, which
  `git` asks to install the first time it runs). `./lma-local` itself needs only a
  POSIX shell and Docker; `make local-smoke` also uses `curl`, which macOS and most
  Linux distributions include.
- **AWS credentials** for an account that can use Amazon Bedrock's default models in
  `LMA_LOCAL_AWS_REGION` (`us-east-1` unless you set it): an IAM Identity Center
  (SSO) profile, another profile in `~/.aws`, or keys in your shell. They are also
  what Amazon Transcribe uses if you choose it in place of the local speech engine.
  See [AWS credentials](#aws-credentials).

The first `make local-up` builds four images and takes several minutes (about ten on a
recent laptop; most of it is the transcriber's media tools, the web UI and the Virtual Participant's
browser). Later starts
take seconds. The images are built on your machine for its own architecture,
`linux/amd64` or `linux/arm64`. DynamoDB Local is not built: it runs from AWS's own
image, `public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local`, which Docker pulls on
each machine the first time, and which is used under its own
[licence](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/DynamoDBLocal.html).

## Commands

| Command | What it does |
|---|---|
| `make local-up` / `./lma-local up` | Build what changed, check your AWS credentials, start everything, wait until it answers, print the addresses and password |
| `make local-down` / `./lma-local down` | Stop it; meetings, settings and the password are kept |
| `make local-reset` / `./lma-local reset` | Stop it and delete its data: meetings, transcripts, settings, password and signing key |
| `make local-password` / `./lma-local password` | Print the sign-in password |
| `./lma-local status` | The containers and the server's health |
| `./lma-local logs [service]` | Recent logs (`lma`, `transcriber`, `asr`, `vp`, `dynamodb`) |
| `./lma-local check-aws` | Run only the AWS credentials check (see [AWS credentials](#aws-credentials)) |
| `./lma-local settings` | The `LMA_LOCAL_*` settings it starts with, from your shell and `.lma-local/config.env` |
| `make local-smoke` / `./lma-local smoke` | Stream a test recording through it and check the result (see [Tests](#tests)) |
| `./lma-local vp-smoke [--platform TEAMS\|ZOOM\|GOOGLE_MEET]` | Launch a Virtual Participant into a meeting that does not exist, follow it to the platform's join page, and end it |
| `./lma-local vp-consent-check` | Record a meeting's consent and an evidence image through the Virtual Participant's own clients, without a meeting |

## Settings

Set these in your shell before `./lma-local up`, or as `NAME=value` lines in
`.lma-local/config.env` in the repository (that directory is never committed).
When a variable is set in both places, the value in your shell is used, so
`LMA_LOCAL_PORT=9000 ./lma-local up` overrides a port in the file for that run.
`./lma-local settings` prints the settings it will start with.

| Variable | Default | Meaning |
|---|---|---|
| `LMA_LOCAL_PORT` | `8787` | The web UI's port on `127.0.0.1`, which also serves the API and the MCP server (`/mcp`) |
| `LMA_LOCAL_TRANSCRIBER_PORT` | `8081` | The WebSocket transcriber's port on `127.0.0.1` |
| `LMA_LOCAL_SPEECH` | `asr` | `asr`: the local speech engine. `transcribe`: Amazon Transcribe, with your AWS credentials |
| `LMA_LOCAL_AWS` | `on` | `on`: the AI features use Amazon Bedrock with your credentials or your Amazon Bedrock API key, which `up` checks first. `off` is for tests only (the public CI has no AWS credentials): it starts with no AI feature working |
| `LMA_LOCAL_AWS_DIR` | `~/.aws` | The AWS configuration directory mounted (read-only) for the server; on Windows with WSL 2, see [Windows](#windows) |
| `LMA_LOCAL_AWS_REGION` | `us-east-1` | The Region for Amazon Bedrock and Amazon Transcribe |
| `LMA_LOCAL_ASR_BUNDLE` | `fastconformer-titanet-small` | The speech model bundle, an id in `lma-asr-microvm-stack/source/catalog.json` |
| `LMA_LOCAL_ASR_THREADS` | `4` | CPU threads for the speech engine |
| `LMA_LOCAL_PASSWORD` | generated | A sign-in password of your choice, 8 characters or more |
| `LMA_LOCAL_VP` | `on` | `off` leaves the Virtual Participant container out, which saves its image build and memory |
| `LMA_LOCAL_VP_SLOTS` | `1` | How many Virtual Participants can be in meetings at the same time; each needs its own memory |
| `AWS_BEARER_TOKEN_BEDROCK` | unset | An Amazon Bedrock API key to use instead of AWS credentials, for Amazon Bedrock only; set it in the shell, never in `config.env` (see [Amazon Bedrock API key](#amazon-bedrock-api-key)) |
| `LMA_LOCAL_IMAGE_TAG` | `latest` | The tag of the images it builds, for a second checkout on the same machine (with `COMPOSE_PROJECT_NAME` and other ports) |

## What runs

| Container | Image | What it is |
|---|---|---|
| `lma` | built from `local-deployment/lma/Dockerfile` | The web UI, the local sign-in, the LMA API and its realtime WebSocket, and the stack's functions |
| `transcriber` | built from `lma-websocket-transcriber-stack/source/app` | The same WebSocket transcriber a stack runs on AWS Fargate |
| `asr` | built from `local-deployment/asr/Dockerfile` | LMA's streaming speech recognition and diarization server ([MicroVM ASR](microvm-asr.md)) |
| `vp` | built from `lma-virtual-participant-stack/backend` | The [Virtual Participant](virtual-participant.md), the same image a stack runs; waits for a meeting to join |
| `dynamodb` | AWS's DynamoDB Local image (`public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local`), pulled, not built | The tables: meetings, transcripts, configuration |

The browser connects to two ports, both on `127.0.0.1`: the web UI and API, and the
transcriber, which the **Stream Audio** page streams to. Meeting audio goes from the
transcriber to the speech engine, and its transcript segments are handed to the call
event processor, which writes them through the LMA API and publishes them to the
browser over the realtime WebSocket, as on a stack.

The `lma` container runs the code a stack deploys, from the same source tree: the API's
authorizer, dispatcher and realtime handler, the call event processor, the resolver
functions, the meeting assistant and its orchestrator, the summary, and the MCP server
and its API key authorizer. Each function
runs in a process of its own, with the environment and the timeout its CloudFormation
template gives it, and one invocation at a time in each process. An invocation that comes
while all of a function's processes are busy gets another process, as Lambda starts
another execution environment, up to four per function; the further processes stay for
the next invocations, and each holds its own copy of the function's code in the `lma`
container's memory. What a stack does with AWS services, the local deployment does in that container:

- **Amazon Kinesis** (the call data stream): a queue in the server that hands the
  records to the call event processor in order, in the event shape Lambda uses.
- **AWS Step Functions, Amazon ECS and EventBridge Scheduler** (launching and stopping
  a Virtual Participant): launch jobs in the server, which the `vp` container takes;
  see [Virtual Participant](#virtual-participant).
- **AWS Lambda** invocations between functions: the server runs the named function.
- **Amazon DynamoDB**: DynamoDB Local, kept in a Docker volume.
- **Amazon S3**: the few documents the functions write (the transcript and summary
  documents) and the consent evidence images a Virtual Participant takes are files in
  the server's data volume.
- **Amazon Cognito**: the [local user](#sign-in). The MCP functions' two reads of a
  user (`AdminGetUser` and `AdminListGroupsForUser`) are answered for the local user.
- **Amazon API Gateway** in front of the MCP server: the server hands each `/mcp`
  request to the MCP API key authorizer and, when it allows the request, to the MCP
  server function, in the events API Gateway gives them.
- **AWS Secrets Manager**: a key generated on first start, kept in the data volume.

On first start the server creates the tables and seeds the configuration with the
shipped defaults, with four changes for a local deployment: meetings are transcribed
by the local speech engine (unless `LMA_LOCAL_SPEECH=transcribe`), audio is not
recorded, live guidance and whiteboards are on for new meetings (see
[AI features](#ai-features)), and [meeting consent](#meeting-consent) is in Notify mode. These are the deployment's defaults, laid down again at
every start; what you change on the **Configuration** page is kept over them.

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

The AI features need Amazon Bedrock, so `./lma-local up` needs AWS credentials, or an
Amazon Bedrock API key instead (see [Amazon Bedrock API key](#amazon-bedrock-api-key)).
It gives the `lma` container your `~/.aws` directory, mounted read-only, and
`AWS_PROFILE` or the `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and
`AWS_SESSION_TOKEN` variables if they are set in your shell.

Before it starts anything, `up` checks them in a one-off container of the server's
image, with exactly what the server would get, so your computer needs nothing but
Docker for it (`./lma-local check-aws` runs the check alone). The check passes only when
credentials resolve and each of the two default models, the summary model and the
meeting assistant model of the [Configuration Guide](configuration-guide.md), answers
an Amazon Bedrock request of at most four output tokens in `LMA_LOCAL_AWS_REGION`. That costs two very small
model requests on each `up`. If the check fails, `up` stops and says what to do:

| What it says | What to do |
|---|---|
| No AWS credentials were found | Set `AWS_PROFILE` to a profile in `~/.aws` (`aws configure sso` makes one), or export the key variables. A `~/.aws/config` with no credentials in it does not count. |
| The IAM Identity Center (SSO) sign-in has expired | Run `aws sso login --profile <profile>`, then `./lma-local up` again. |
| AWS refused your credentials | They have expired or are not valid: sign in again or get new keys. |
| Your credentials may not invoke `<model>` | Allow `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on the model and its inference profile, and check the model is available to your account in the Amazon Bedrock console, or use another Region. |
| `<model>` cannot be used in `<Region>` | Set `LMA_LOCAL_AWS_REGION` to a Region that offers it. |

Credentials that only your computer can read do not reach the container: an EC2
instance profile, or a `credential_process` that runs a program the container does not
have. Export them into your shell first, for example
`eval "$(aws configure export-credentials --format env)"`. Such credentials expire
(an instance profile's after a few hours): export them again and run `./lma-local up`
when the assistant starts answering with an error.

The server sends only Amazon Bedrock requests to AWS, and the credential lookups they
need: AWS STS `AssumeRole` and `AssumeRoleWithWebIdentity`, and IAM Identity Center
`GetRoleCredentials` and `CreateToken`, no other operation of those services. The check
sends the same and nothing more. Every other AWS call the functions make is answered by
the server or refused with `NotAvailableLocally` before it is signed, so a local
deployment never reads or changes resources in your account. The server's own calls to
the tables use fixed local credentials, never yours.

Everything that uses Amazon Bedrock is billed to your account at its prices; see
[AI features](#ai-features) for what does. The models are the shipped defaults; change
them on the **Configuration** page (the check at the next `up` still checks the
defaults).

With `LMA_LOCAL_SPEECH=transcribe`, the transcriber also gets your credentials and
streams meeting audio to Amazon Transcribe instead of the local engine. In that mode the
transcriber uses them for every call it makes, including its calls to the local tables
and to the server's stream endpoint; those stay on your machine, but they are signed
with your credentials.

`LMA_LOCAL_AWS=off` starts the deployment with no credentials, and `up` then skips its AWS step.
It is meant for tests only, such as the GitHub workflow, which has no AWS credentials:
the transcript, the meeting pages, configuration and the MCP server work, and every AI
feature fails at its first Amazon Bedrock request.

## Amazon Bedrock API key

If you need AWS for Amazon Bedrock only, which is the case with the default speech engine
(`LMA_LOCAL_SPEECH=asr`), an Amazon Bedrock API key can stand in for AWS credentials.
Export it in your shell as `AWS_BEARER_TOKEN_BEDROCK` before `./lma-local up`. The AWS
SDK in the `lma` container sends it to Amazon Bedrock as a bearer token, and sends
nothing else to AWS with it.

```bash
export AWS_BEARER_TOKEN_BEDROCK=bedrock-api-key-...   # the key you generated
./lma-local up
```

`up` runs the same check as with credentials, a request of at most four output tokens
to each of the two default models, but sends them with the key. When it is ready it
prints `Amazon Bedrock: on (Amazon Bedrock API key)`.

### Creating a short-term key

Use a short-term key. It is valid for up to 12 hours, and never longer than the AWS
session that generated it. It works only in the Region it was generated for, so generate
it for `LMA_LOCAL_AWS_REGION` (`us-east-1` unless you changed it). Either:

- in the [Amazon Bedrock console](https://console.aws.amazon.com/bedrock/), in that
  Region, open **API keys** and generate a short-term API key, then copy it; or
- with the `aws-bedrock-token-generator` package for Python, on a computer where your AWS
  credentials work:

  ```bash
  pip install aws-bedrock-token-generator
  export AWS_BEARER_TOKEN_BEDROCK=$(python3 -c \
    'from aws_bedrock_token_generator import provide_token; print(provide_token(region="us-east-1"))')
  ```

The identity that generates the key needs `bedrock:CallWithBearerToken`, and the model
permissions it would need without a key: `bedrock:InvokeModel` and
`bedrock:InvokeModelWithResponseStream` on the default models and their inference
profiles. When the key expires, the assistant and the other AI features start answering
with an error. Generate a new key, export it, and run `./lma-local up` again, which
restarts the server with the new key.

Avoid long-term API keys. A long-term key belongs to an IAM user and stays valid until it
expires or is deleted, so it is a long-lived secret that gives whoever holds it Amazon
Bedrock access billed to your account. AWS recommends long-term keys only for exploring
Amazon Bedrock. If you use one anyway, give it the shortest expiry you can, give its IAM
user nothing but the Amazon Bedrock permissions above, and delete the key when you have
finished.

### What the key covers

The key is used only for Amazon Bedrock, and it covers every AI feature of the local
deployment: the meeting assistant and its wake phrase, the end-of-meeting summary, speaker
naming, the agenda, live guidance, whiteboards and the check of meeting consent evidence.
The transcript, the meeting pages, the Virtual Participant and the MCP server need no AWS
at all.

The key does not cover Amazon Transcribe. With `LMA_LOCAL_SPEECH=transcribe` you also need
AWS credentials; with a key alone, `up` refuses to start and says so. The features that
stay off in a local deployment (see [What it does not do](#what-it-does-not-do)), such as
knowledge bases, would not work with a key either, because they use other AWS services,
which do not accept one.

### When credentials are also set

When the key and AWS credentials are both available, Amazon Bedrock uses the key. That is
the AWS SDK's own rule: whenever `AWS_BEARER_TOKEN_BEDROCK` is set, it authenticates
Amazon Bedrock requests with the key instead of signing them with credentials. Your
credentials are then used only by the transcriber, with `LMA_LOCAL_SPEECH=transcribe`. To
use your credentials for Amazon Bedrock, run `unset AWS_BEARER_TOKEN_BEDROCK` and then
`./lma-local up` again.

### How the key is handled

The key is passed from your shell to the `lma` container only, as the AWS key variables
are. It is not given to the transcriber or the Virtual Participant, and it is not written
to a file: `up` refuses a `.lma-local/config.env` that sets it. The launcher and the
check never print it, and every log handler of the server and of the functions it
runs replaces a key in a log line, a logged error or a logged field with
`<redacted Amazon Bedrock API key>`. The server's guard (`scripts/local/aws_guard.py`)
decides where a call goes from its service and operation, before the AWS SDK
authenticates the request, so a request made with the key is routed in the same way as
one signed with credentials, and only Amazon Bedrock requests reach AWS. As with exported
credentials, anyone who can use Docker on your computer can read the key from the
container's environment (`docker inspect`).

The AWS SDK for Python sends the key from botocore 1.39.0 on; the server's image has a
later botocore (1.45).

## AI features

Every AI feature that needs nothing from AWS but Amazon Bedrock is on. Each one runs the
same function a stack runs, in the `lma` container.

| Feature | On by default | How to check it works |
|---|---|---|
| Meeting assistant (the meeting page's assistant panel) | Yes | Ask a question about the meeting in the assistant panel and get an answer. |
| Wake phrase ("OK assistant, ..." said in the meeting) | Yes | Say "OK assistant, what have we decided so far?" while streaming; the answer appears in the transcript as the assistant's. |
| End-of-meeting summary | Yes | Stop streaming; the summary appears on the meeting page within a minute. |
| Speaker naming | Yes, at the end of a meeting | Stream with **Identify separate speakers** ticked, have each speaker say their name; at the end, the speaker labels become the names. |
| Agenda | Yes, after 5 minutes | After five minutes of a meeting with no agenda, the meeting page shows one derived from what was said. |
| Live guidance | Yes (turned on for local deployments) | After about 10 finished segments the meeting page's guidance panel is updated every 90 seconds; prepare a checklist for the meeting to see checklist progress. |
| Whiteboards | Yes (turned on for local deployments) | A meeting gets a **Decisions and open questions** whiteboard, which the assistant fills in during and at the end of the meeting. |

What uses other AWS resources stays off: see [What it does not do](#what-it-does-not-do).
The meeting assistant's settings for requests made in a meeting with the wake phrase
(which tools such a request may use, under **Meeting Assistant** on the
**Configuration** page) keep their shipped defaults.

## MCP server

The local deployment serves LMA's MCP server as a stack does: the same tools (see
[MCP Tools Reference](mcp-tools-reference.md)), the same transport (MCP streamable HTTP,
JSON-RPC over `POST`) and the same personal MCP API keys
([MCP API Key Authentication](mcp-api-key-auth.md)). A stack's URL is
`https://<api>.execute-api.<region>.amazonaws.com/mcp`; a local deployment's is

```
http://127.0.0.1:8787/mcp
```

on the web UI's port (`LMA_LOCAL_PORT`), so it publishes no other port.

To connect an agent on your computer:

1. Sign in to the web UI, open **MCP Servers** and its **Hosted MCP Access** tab, and
   choose **Generate API Key**. Choose **Read only** for an agent that only reads
   meetings, or **Read and write** for one that may also start, share or change them.
   Copy the key: it is shown once. One key per user; revoke it on the same page.
2. Give your MCP client the URL and the key, in an `x-api-key` header (or
   `Authorization: Bearer <key>`). For a client that reads an `mcpServers` file, such
   as Claude Code's `.mcp.json`:

   ```json
   {
     "mcpServers": {
       "lma-local": {
         "type": "http",
         "url": "http://127.0.0.1:8787/mcp",
         "headers": { "x-api-key": "${LMA_MCP_API_KEY}" }
       }
     }
   }
   ```

   with the key in the `LMA_MCP_API_KEY` environment variable, or, with Claude Code's
   command line:
   `claude mcp add --transport http lma-local http://127.0.0.1:8787/mcp --header "x-api-key: $LMA_MCP_API_KEY"`.
   A client that runs only local (stdio) servers can reach it through a bridge such as
   `npx mcp-remote http://127.0.0.1:8787/mcp --header "x-api-key:${LMA_MCP_API_KEY}"`.
3. Ask the agent to list your meetings: it calls `list_meetings`.

What differs from a stack:

- **API keys only.** A stack also offers an OAuth endpoint (an Amazon Bedrock
  AgentCore gateway signed in with Amazon Cognito); a local deployment has no user
  pool, so it has no OAuth endpoint, and the **Hosted MCP Access** tab shows only the
  API key endpoint.
- **`POST` only.** A request with another method (`GET`, which asks for a server-sent
  event stream, or `DELETE`) is answered `405`, which the transport allows a server
  that offers neither. Clients then continue over `POST`.
- The tools that need what a local deployment does not have answer with an error, as
  they do on a stack without it: searching the transcript knowledge base, and the
  Virtual Participant tools until a local deployment runs one.

The server accepts only requests that name it `127.0.0.1:<port>` or `localhost:<port>`
as their `Host`, and refuses a request a web page on another origin makes (its
`Origin` header); MCP clients send no `Origin`, so they are accepted.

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

In Docker volumes of the `lma-local` Compose project: `tables` (DynamoDB Local),
`state` (the password, the signing key, the pagination key, the summary documents and
the consent evidence images), `public` (the signing key's public half, for the
transcriber), and `vp-api` and `transcriber-api` (each backend container's key for its
API function, mounted by the server and that container only). They survive
`./lma-local down` and Docker restarts; `./lma-local reset` deletes them.

The repository's `.lma-local/` directory holds only your `config.env`, if you made
one. Your AWS credentials are not copied into it: `~/.aws` is mounted read-only, and
`AWS_PROFILE` and the `AWS_*` key variables are passed from your shell to the
container when it starts.

## How it is kept on this machine

- The two published ports are published on `127.0.0.1` only. The speech engine,
  DynamoDB Local, the Virtual Participant and the server's internal endpoint are
  reached only on the deployment's own Docker network and publish nothing. No
  container is given the Docker socket.
  `scripts/local/test_local_deployment.py` and `scripts/local/test_local_vp.py` check
  the compose files for these rules.
- On the internal endpoint, a backend's calls to its API function, a Virtual
  Participant's launch jobs and its evidence images are taken only when signed with
  that backend's key, which the server generates and writes into a volume that only
  the server and that container mount. Each key is taken as its own backend's identity
  and field list, as `lma-ai-stack/deployment/lma-ai-api.yaml` gives them, and no
  other.
- The server answers only requests that name it as `127.0.0.1:<port>` or
  `localhost:<port>`, and only browser requests from that origin. This applies to the
  MCP server too, which is on the same port.
- Inside its container the server listens on all of the container's addresses, which is
  what a published port reaches; it refuses to do so outside a container.
- The server does not run as root, and the credentials mount is read-only.

To use it from another computer, forward the ports over SSH
(`ssh -L 8787:127.0.0.1:8787 -L 8081:127.0.0.1:8081 <host>`) rather than publishing
them more widely.

## What it does not do

These need a stack, or are not yet available locally:

- **More than one user**, sharing between users, and user management. There is one Admin.
- **Recording**: meeting audio and screen video are not recorded, so there is no playback.
- **Event-driven features**: follow-up schedules, and meeting event notifications to
  Amazon EventBridge.
- **Amazon CloudFront and AWS WAF**, custom domains, and the embeddable pages.
- **Upload Audio**, the Chrome extension and the desktop capture apps.
- **Features that need AWS services other than Amazon Bedrock**: translation in the
  meeting page (Amazon Translate), sentiment analysis (Amazon Comprehend), knowledge
  bases (the document search and meeting history tools, Amazon Bedrock Knowledge
  Bases), and web search for the assistant (a Tavily key in AWS Secrets Manager);
  live guidance's fact checks and lookups, which research with those tools, stay at
  their shipped default, off.
- **External MCP servers for the assistant**: the **External MCP Servers** tab of the
  MCP Servers page is not available (installing a server needs AWS CodeBuild and
  AWS KMS). LMA's own MCP server, for your agents, is (see [MCP server](#mcp-server)).
- **MCP over OAuth**: the MCP server takes API keys only.
- Voice enrollment.
- The Virtual Participant's limits are in [Its limits](#its-limits).
- **Windows** has not been tested yet (see [Windows](#windows)).

## Virtual Participant

The local deployment runs the [Virtual Participant](virtual-participant.md): the same
meeting bot a stack runs, from the same image source, built for your machine's
architecture (CloakBrowser's patched Chromium is native on `linux/arm64`, so it runs
on Apple silicon). The components a stack adds to the Virtual Participant image when
it is deployed (ffmpeg, the CloakBrowser Chromium build, and the Zoom and Azure
Communication Services SDKs; see [Deployment artifacts](deployment-artifacts.md)) are
installed by the local image build instead, from their publishers, so the build needs
HTTPS access to them and a launch downloads nothing. Launch it from the web UI as on a stack: **Virtual Participant ▸
Create**, give the meeting's platform and ID or link (and its passcode if it has one),
and choose **Join now**, or a time to join a meeting later. **Leave** (or "LMA leave" typed
in the meeting chat) ends it.

How it is launched: on a stack, the Create button's `startVirtualParticipant` starts
the launcher state machine, which starts one ECS task or MicroVM for the meeting, and
**Leave** stops that task. Locally the same Virtual Participant Manager runs, and the
server stands in for the state machine and ECS: a launch is a job the `vp` container
takes, and leaving asks that container to stop the VP, which leaves the meeting as an
ECS task does when it is stopped. A scheduled VP is launched by the server two
minutes before its meeting, as its EventBridge schedule would. The container runs one
meeting at a time; after each meeting it exits and Docker starts it again, with
empty temporary directories, for the next. Set `LMA_LOCAL_VP_SLOTS` to have more than
one at once. A VP whose container stops without saying how its meeting ended (out of
memory, for example) is marked **Failed** on its page within about four minutes. A
launch that no container takes within 30 minutes (every slot is in a longer meeting)
is marked **Failed** too. With `LMA_LOCAL_VP=off` or `LMA_LOCAL_SPEECH=transcribe` a
launch is refused, and the VP's page says it could not be launched. The server
keeps its launches in its data volume, so a restart of the `lma` container neither
ends the meetings under way nor loses the launches waiting for a container. A
scheduled VP whose meeting started more than 15 minutes ago (the computer was off at
its time) is not launched; its page shows it failed, because the meeting's time passed
while the local deployment was not running.

The VP reaches LMA as on a stack: its status, meeting and consent calls go to its own
backend API function (`VirtualParticipantBackendApiFunction`) with its own identity
and field list, its transcript goes through the call data stream, and its meeting
audio goes to the local speech engine. It is given no AWS credentials, and every AWS
call it makes goes to the deployment.

### Memory

The Virtual Participant's Chromium is the largest part of the deployment. Measured with
`docker stats` every two seconds on a Linux x86_64 host, from the launch to the end of
a VP held on each platform's join page (a meeting that does not exist; Amazon Bedrock
on, the default speech bundle), the highest of two runs on each platform:

| Container | Highest memory seen |
|---|---|
| `vp`, on Teams' join page | 1.53 GiB |
| `vp`, on Zoom's join page | 1.10 GiB |
| `vp`, on Google Meet's join page | 1.23 GiB |
| `lma` | 0.55 GiB |
| `dynamodb` | 0.34 GiB |
| `asr` | 0.30 GiB |
| `transcriber` | 0.04 GiB |

So the deployment with one Virtual Participant took up to about 2.8 GiB. Give Docker at
least **6 GB** with the Virtual Participant on, and about 1.5 GB more for each further
slot (`LMA_LOCAL_VP_SLOTS`). A VP inside a real meeting, decoding the participants'
video and streaming its audio to the speech engine, has not been measured yet and is
expected to need more than on a join page; on a stack each VP has 4 GB. The container
also gets 1 GB of shared memory (`shm_size`), which Chromium needs and Docker counts
within its memory. With `LMA_LOCAL_VP=off` the 4 GB minimum above holds.

### Its limits

- **No live view.** The VP's screen is not shown on its page, so a meeting that asks
  for something by hand (a CAPTCHA, a sign-in) cannot be helped through it; the VP
  waits, then gives up. Its noVNC port is not published.
- **The local speech engine only.** With `LMA_LOCAL_SPEECH=transcribe` the VP is not
  started.
- **No voice assistant, avatar, video recording, stored Zoom account or Zoom Meeting
  SDK join**: these need AWS services or third-party keys the local deployment does
  not pass to it. The VP joins as a guest with its browser.
- **The chat assistant** ("LMA ask" in the meeting chat) needs Amazon Bedrock on.
- The meeting platforms see the VP's traffic as coming from your computer's network.
  Some meetings refuse guests, or ask a guest to wait in a lobby; see
  [Virtual Participant](virtual-participant.md).

## Meeting consent

[Meeting consent](meeting-consent.md) is on in a local deployment, in **Notify** mode:
the Virtual Participant posts the notice in the meeting chat when it joins, reads
replies typed there or said aloud, and an objection stops transcription;
**Stream Audio/Video** shows the notice and asks you to confirm before it streams.
Change the mode on the **Configuration** page (**Meeting Consent**), or for one
meeting when you create its Virtual Participant; a change is kept across restarts.

The consent record shows in the meeting's **Consent** section of its page: the notice
and when it was posted, each reply, the status history, and the evidence screenshots
the VP took, which open from links the server checks and serves. With Amazon Bedrock
on, each screenshot is also checked by the evidence check model. Screenshots sent by
Stream Audio/Video with its consent step are not stored locally; its consent step and
the meeting's consent record are.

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
5. creates an MCP API key as the MCP Servers page does, requires requests with no key,
   a wrong key or another site's `Origin` to be refused, connects to `/mcp` with an MCP
   client (the `mcp` Python package), lists the tools, calls `list_meetings` and requires
   the meeting in its answer, then revokes the key (it skips this step, and says so, when
   the local user already has a key, which it does not revoke);
6. with Amazon Bedrock on, asks the meeting assistant a question and requires an answer,
   then requires the end-of-meeting summary;
7. with Amazon Bedrock on, writes a scripted seven-minute meeting into the call data
   stream (`scripts/local/ai_smoke.py`), in which two unnamed speakers introduce
   themselves, decide things and say the wake phrase, and requires the assistant, live
   guidance, whiteboards, the agenda, speaker naming and the summary to have used Amazon
   Bedrock for it (the meeting's cost record lists each), the speakers to be named, an
   agenda, a filled-in whiteboard and a summary. It costs a few cents of Amazon Bedrock
   use.

`make local-smoke` then fetches the web UI from the host with `curl`, which checks
the port as it is published on `127.0.0.1`. `./lma-local smoke` runs the same test
without that last step.

`./lma-local vp-smoke` launches a Virtual Participant, with the requests the web UI's
Create button makes, into a meeting that does not exist (Teams by default; `--platform
ZOOM` or `GOOGLE_MEET` for the others). It requires the VP to reach the platform's join
page (status **Joining**), keeps it there for 45 seconds, ends it, and requires it to be
**Ended**. `./lma-local vp-consent-check` runs, inside the VP's image with its own
clients and key, a meeting's consent: it starts a meeting, records the notice and a
reply, stores an evidence image and adds it to the record, checks that nothing else
can be stored, and reads the record back. Neither needs a real meeting; joining one,
with consent given and refused in its chat, is tested by hand.

The unit tests of the server, its sign-in, its stream, its process model and the compose
files are in `scripts/local/test_local_deployment.py`, and those of the AWS check, the
launcher's handling of it, the AI features' settings and the MCP server in
`scripts/local/test_local_ai_mcp.py`, and those of the Virtual Participant's launch
path, its endpoint and its keys in `scripts/local/test_local_vp.py` (`make
test-local`; no Docker and no AWS). The VP's own launcher is tested by its `npm
test` (`src/local-launcher.test.ts`). The GitHub workflow **Local deployment** runs the
smoke test, `./lma-local vp-smoke` and `./lma-local vp-consent-check` on Linux x86_64 and
Linux arm64,
with `LMA_LOCAL_AWS=off`, on pull requests, and nightly once a scheduled start is in place (see
[The GitHub nightly](scheduled-integration-tests.md#the-github-nightly)). The GitLab job
`local_deployment_nightly` runs them nightly with Amazon Bedrock on, steps 6 and 7
included, in AWS CodeBuild (see
[Scheduled Integration Tests](scheduled-integration-tests.md#the-local-deployment-nightly)).
On your own computer, the project skill `.claude/skills/local-deployment-test/SKILL.md`
has a Claude Code session check the prerequisites, run these tests with your
credentials, connect itself to the MCP server, and guide you through the tests that
need a person: the web UI, the AI features as you see them, and a Virtual Participant
in a real meeting with consent given and refused.

## Handing it out to others

An IT team can build the local deployment once, push its images to a private registry
and give end users a release bundle that runs them, with no clone of this repository,
no build, and no git or make: [Distributing the local deployment](local-deployment-distribution.md)
(`make local-release`, then `./lma-local up` and `./lma-local update` in the bundle).

## Troubleshooting

- **`Docker is not running`**: start Docker Desktop and run the command again.
- **A port is already in use**: set `LMA_LOCAL_PORT` or `LMA_LOCAL_TRANSCRIBER_PORT`.
- **`up` stops at the AWS check**: it prints what to do; see
  [AWS credentials](#aws-credentials). `./lma-local check-aws` runs the check again.
- **The assistant answers with an error**: check `./lma-local logs lma` for the Amazon
  Bedrock error. The usual cause is credentials that expired after `up` (`aws sso
  login`, or export them again, then `./lma-local up`), an Amazon Bedrock API key that
  expired (generate a new one, export it, then `./lma-local up`), or a model you chose on the
  Configuration page that your account cannot use in `LMA_LOCAL_AWS_REGION`.
- **An MCP client gets `403`**: the key is missing, revoked or mistyped (send it as
  `x-api-key`), or the client sends an `Origin` header of another site. `421` means the
  URL names the server by another name than `127.0.0.1` or `localhost`.
- **No transcript**: check `./lma-local logs transcriber asr`. The speech engine needs a
  minute after its first start; `./lma-local status` shows when it is healthy.
- **The Virtual Participant fails or never joins**: `./lma-local logs vp`. A VP marked
  failed because its container stopped is usually short of memory; see
  [Memory](#memory).
- **Start again from nothing**: `./lma-local reset`, then `./lma-local up`.

## Windows

The local deployment is meant to run on Windows with Docker Desktop and WSL 2, and a
PowerShell launcher is planned; neither has been tested yet. What is known now:

- Run `./lma-local` in a WSL 2 shell, from a clone made inside WSL (for example under
  `~/`), not under `/mnt/c`: the shell scripts must keep LF line endings, which the
  repository's `.gitattributes` asks for, and Docker builds are much slower from the
  Windows file system.
- Inside WSL, `~/.aws` is WSL's own home directory, not `%USERPROFILE%\.aws`. To use the
  AWS configuration you made in Windows, set
  `LMA_LOCAL_AWS_DIR=/mnt/c/Users/<you>/.aws`, or run `aws configure sso` inside WSL.
  An IAM Identity Center sign-in made with the Windows AWS CLI is found there too, but
  `aws sso login` must then be run in Windows when it expires.
- Docker Desktop publishes the two ports on Windows' own `127.0.0.1`, so the browser
  and MCP clients on Windows reach `http://127.0.0.1:8787` as on Linux and macOS.
- There is no native PowerShell launcher yet: `./lma-local` is a POSIX shell script.
- The Virtual Participant uses only named Docker volumes, no host networking and no
  host path except the consent check's script (`./lma-local vp-consent-check` mounts
  `scripts/local/vp_consent_check.mjs` read-only), and depends on no host user id. Its
  image downloads its Chromium for the machine's architecture when it is built. It has
  not been run under Docker Desktop on Windows yet; give WSL 2 and Docker Desktop at
  least the memory in [Memory](#memory).
