---
title: "Developer Guide"
---

# Developer Guide

This guide describes how to build the LMA project from source code, run local development, and contribute.

## Table of Contents

- [Prerequisites](#prerequisites)
- [Repository Structure](#repository-structure)
- [Building and Publishing](#building-and-publishing)
- [Local UI Development](#local-ui-development)
- [WebSocket Server](#websocket-server)
- [Virtual Participant](#virtual-participant)
- [WebSocket Test Client](#websocket-test-client)
- [Linting](#linting)
- [Continuous Integration](#continuous-integration)
- [Customization Entry Points](#customization-entry-points)
- [Contributing](#contributing)

## Prerequisites

You need the following installed on your machine:

| Dependency | Version |
|------------|---------|
| bash | Linux, macOS, or Windows WSL |
| Node.js | >= 22.22.2 (the exact pin is in `.nvmrc`; `make setup-node` installs it via nvm) |
| npm | Bundled with Node.js |
| Docker | Running, with the buildx plugin (`docker buildx version`). The publish builds the WebSocket transcriber and Virtual Participant container images with it, and SAM builds the Lambda bundles in a container. On macOS, use Docker Desktop, which includes buildx. On a host without Docker the publish can build the images in AWS CodeBuild instead, with `SAM_BUILD_IN_CONTAINER=false` for the Lambda bundles (on an x86_64 Python 3.12 host only); see [Building the images without Docker](deployment-artifacts.md#building-the-images-without-docker). |
| zip | Any version |
| Python | >= 3.10, with pip3 (the LMA SDK and CLI need it). `make setup` builds `.venv` from pyenv's Python if it is new enough, else `python3` if it is new enough, else the newest of `python3.13` to `python3.10` on `PATH`, and stops with an error otherwise |
| virtualenv | `pip3 install virtualenv` |
| AWS CLI | Configured with credentials |
| AWS SAM CLI | >= 1.118.0 |

## Repository Structure

```
lma-main.yaml                    # Main CloudFormation orchestration template
publish.sh                        # Build and publish script
VERSION                           # Current version (0.3.0)
lma-ai-stack/                     # Core: Lambdas, AppSync, DynamoDB, UI
  ├── deployment/                 # CloudFormation templates
  ├── source/
  │   ├── lambda_functions/       # 19 Python Lambda functions
  │   ├── lambda_layers/          # Shared Python/Node layers
  │   ├── appsync/                # GraphQL schema and 39 resolvers
  │   └── ui/                     # React web application
  ├── Makefile                    # Build orchestration
  └── config.mk                  # Build configuration
lma-websocket-transcriber-stack/  # WebSocket server (TypeScript/Fastify on Fargate)
lma-virtual-participant-stack/    # VP (TypeScript/Playwright + CloakBrowser on ECS)
lma-vpc-stack/                    # VPC networking
lma-cognito-stack/                # Cognito auth
lma-meetingassist-setup-stack/    # Strands agent config
lma-bedrockkb-stack/              # Bedrock Knowledge Base
lma-llm-template-setup-stack/     # LLM prompt templates
lma-chat-button-config-stack/     # Chat button config
lma-nova-sonic-config-stack/      # Nova Sonic config
docs/                             # Documentation (you are here)
```

## Building and Publishing

### Using LMA CLI (Recommended)

Set up your development environment (installs Node.js, Python venv, SDK, and CLI):

```bash
make setup
```

#### Check Prerequisites

```bash
lma-cli check-prereqs
```

#### Build and Deploy in One Step

The simplest way to build from source and deploy:

```bash
lma-cli deploy --stack-name LMA --from-code . --admin-email user@example.com --wait
```

This builds all stacks, publishes artifacts to S3, and deploys the CloudFormation stack in one command. Use `--wait` to monitor progress with real-time event streaming.

#### Publish Only (without deploying)

```bash
lma-cli publish --source-dir . --region us-east-1
```

This packages all sub-stacks, uploads to S3, and outputs a CloudFormation template URL you can use later.

#### What the publish builds

The publish builds everything a stack runs, so that deploying or updating a stack builds nothing (see [Deployment artifacts](deployment-artifacts.md)):

- the web UI (`npm run build` in `lma-ai-stack/source/ui`), uploaded as one zip;
- the browser extension (`npm run build`), uploaded without its `lma_config.json`;
- one source zip per desktop capture app platform, without its `lma-config.json`;
- the WebSocket transcriber and Virtual Participant container images, built with `docker buildx` for `linux/amd64` and uploaded as an OCI image layout under `<prefix>/<version>/images/`.

The images are cached in `.lma-publish/images/` in the checkout (ignored by git), keyed by the files of each build context and by the digest each `FROM` image's tag names when the publish runs, so a publish whose image sources and base images have not changed reuses the image without running Docker's build, and a base image republished with a patch is picked up without `--force`. `lma publish --force` (and `lma deploy --from-code . --clean-build`) rebuilds them without BuildKit's layer cache.

#### Deploy from Published Template

```bash
lma-cli deploy --stack-name LMA --template-url <template-url> --admin-email user@example.com --wait
```

See the [LMA CLI Reference](lma-cli.md) for the full list of options.

Both `lma-cli publish` and `lma-cli deploy --from-code` use content-hash-based checksums to skip rebuilding unchanged stacks on subsequent runs.

#### macOS Notes

Publishing and deploying from source works on both Linux and macOS (including Apple Silicon). On macOS:

- **Docker Desktop** must be installed and running. Docker Desktop handles x86_64 emulation via Rosetta — no additional QEMU setup is needed.
- **Enable Rosetta emulation**: Open Docker Desktop → Settings → General → Enable "Use Rosetta for x86_64/amd64 emulation on Apple Silicon", then restart Docker Desktop.
- **SAM CLI container preference**: If SAM CLI is configured to use Finch (via `/Library/Preferences/com.amazon.samcli.plist`), but Finch is not installed, builds will fail. Fix with:
  ```bash
  sudo plutil -replace DefaultContainerRuntime -string docker /Library/Preferences/com.amazon.samcli.plist
  ```
  Or remove the preference entirely to let SAM CLI auto-detect Docker: `sudo rm /Library/Preferences/com.amazon.samcli.plist`

## Local UI Development

The React UI is in `lma-ai-stack/source/ui/`. The simplest way to start the UI dev server is:

```bash
make ui-start STACK_NAME=<your-stack-name>
```

This automatically retrieves the `.env` configuration from your deployed stack's CloudFormation outputs, installs dependencies, and starts the development server at [http://localhost:3000](http://localhost:3000). The page reloads on edits.

Other npm scripts (run from `lma-ai-stack/source/ui/`):
- `npm test` — Run Jest tests in watch mode
- `npm run build` — Production build to `build/`

## WebSocket Server

The WebSocket transcription server is in `lma-websocket-transcriber-stack/source/app/`.

```bash
cd lma-websocket-transcriber-stack/source/app
npm install
npm run build     # TypeScript compilation
npm test          # Jest tests
```

The server is a TypeScript/Fastify application deployed as a Docker container on ECS Fargate behind an Application Load Balancer.

## Virtual Participant

The VP backend is in `lma-virtual-participant-stack/backend/`.

```bash
cd lma-virtual-participant-stack/backend
npm install
npm run build     # TypeScript compilation
```

### Local Docker Testing

The simplest way to run the VP locally against a deployed LMA stack is via the Makefile:

```bash
make vp-start STACK_NAME=<your-stack-name> PLATFORM=WEBEX MEETING_ID=<meeting-id>
```

This wraps `lma-virtual-participant-stack/backend/local-test.sh`: it fetches configuration from CloudFormation, writes `.env.local`, builds the Docker image, and runs the container with VNC on ports `5900` (VNC client) and `5901` (noVNC web browser).

Other useful targets:

| Target | Purpose |
|--------|---------|
| `make vp-start-dev ...` | Dev mode: source-mounted, auto-reloads on TS changes |
| `make vp-start-reuse ...` | Reuse existing `.env.local` (preserves manually-added secrets like `ELEVENLABS_API_KEY`) |
| `make vp-stop` | Stop and remove the `lma-vp-local-test` container |
| `make vp-logs` | Tail container logs (dev mode) |
| `make vp-shell` | Open a shell inside the running container |

Because the VP runs on Linux in ECS, the most production-like local environment is a Linux EC2 instance edited via VSCode Remote-SSH with VNC previewed on your laptop. For the full workflow (EC2 setup, secret handling, dev-mode auto-reload, and the VSCode stale-port-forwarding gotcha), see [Virtual Participant Local Development](virtual-participant-local-dev.md).


### Manual Step Function Testing

Execute the VP scheduler Step Function directly:

```bash
aws stepfunctions start-execution \
  --state-machine-arn arn:aws:states:us-east-1:123456789012:stateMachine:SchedulerStateMachine-XXXX \
  --input '{"apiInfo":{"httpMethod":"POST"},"data":{"meetingPlatform":"Zoom","meetingID":"12345678","meetingName":"Test","meetingTime":"","userName":"Bob","virtualParticipantId":"<id of a Virtual Participant record>"}}'
```

The input carries no meeting password. The Virtual Participant reads it at startup from the VirtualParticipant table record named by `virtualParticipantId`, so create that record first (with `createVirtualParticipant`, which saves the password).

Supported `httpMethod` values: `POST` (join/schedule), `GET` (list scheduled), `DELETE` (cancel scheduled).

## WebSocket Test Client

A test utility in `utilities/websocket-client/` streams WAV file audio to the WebSocket server:

```bash
cd utilities/websocket-client
npm run setup           # Install dependencies (first time)
npm run build           # Build TypeScript
```

Configure environment variables (export or `.env` file):

```
SAMPLE_RATE=8000
BYTES_PER_SAMPLE=2
CHUNK_SIZE_IN_MS=200
CALL_FROM_NUMBER='LCA-Client'
CALL_TO_NUMBER='+8001112222'
AGENT_ID='TestAgent'
LMA_ACCESS_JWT_TOKEN=<access_token>
LMA_ID_JWT_TOKEN=<id_token>
LMA_REFRESH_JWT_TOKEN=<refresh_token>
```

Get the JWT tokens from an authenticated LMA user session. Then run:

```bash
npm run start -- --uri <WebSocket_Server_Endpoint> --wavfile <file.wav>
```

The WebSocket server endpoint is in the CloudFormation stack Outputs.

## Linting

From `lma-ai-stack/`, the Makefile provides linting targets (requires `CONFIG_ENV` environment variable):

| Target | Tool | What it checks |
|--------|------|----------------|
| `make lint-cfn-lint` | cfn-lint | CloudFormation templates |
| `make lint-yamllint` | yamllint | YAML syntax |
| `make lint-pylint` | pylint | Python code (100 char lines) |
| `make lint-mypy` | mypy | Python type annotations |
| `make lint-bandit` | bandit | Python security |
| `make lint-validate` | SAM CLI | Template validation |

Code style conventions:
- **Python**: Black formatter, Flake8, Pylint. 100-character line limit. Config in `.pylintrc`, `.flake8`.
- **JavaScript/TypeScript**: ESLint (airbnb-base) + Prettier. 120-character line limit, single quotes, trailing commas. Config in `.eslintrc.json`, `.prettierrc`.

## Continuous Integration

Two pipelines run the same set of no-AWS checks:

| Pipeline | File | Triggers |
|----------|------|----------|
| GitHub Actions `Code Checks` | `.github/workflows/code-checks.yml` | Pull requests to `develop` or `main`, and pushes to those branches |
| GitLab `code_checks` | `.gitlab-ci.yml` | Every branch push and merge request |
| GitLab `nightly_integ_tests` | `.gitlab-ci.yml` | A pipeline schedule only — see [Scheduled Integration Tests](scheduled-integration-tests.md) |

Both take the Node.js version from `.nvmrc` at the repository root (22.23.4;
>= 22.23.4 is required by astro 7.4 in the docs site, and >= 22.22.2 by
jsdom 30). That file is the single pin — GitHub
Actions reads it via `node-version-file`, the GitLab job downloads the version
it names, and `make setup-node` installs it with nvm. The pipelines run, in
order:

```bash
make setup-python && make setup-cli-dev
make lint-cfn                                # cfn-lint on all CloudFormation templates
make test-sdk && make test-cli               # LMA SDK + CLI unit tests
make test-lambdas                            # Lambda unit suites (each dir isolated)
make lint-ui-force && make test-ui-force     # React UI eslint + vitest
make lint-typescript                         # tsc + eslint (transcriber, Virtual Participant, websocket-client)
make test-vp && make test-vp-template        # Virtual Participant unit + template tests
make test-ai-stack                           # AppSync contract + AI stack CFN invariants
make test-integ-plumbing                     # Scheduled integ-run machinery (no AWS)
make test-asr                                # ASR MicroVM runtime tests + ruff
cd lma-websocket-transcriber-stack/source/app && npm ci && npm test && npm run smoke
cd lma-browser-extension-stack && npm install && npm test && npm run lint && npm run build
```

None of these need AWS credentials or Docker. The Python unit-test roots also
refuse to reach AWS: the `conftest.py` of each one loads
`scripts/testing/no_real_aws.py`, which replaces the credentials with fake ones
and fails any test that sends a request through botocore, even when the code
under test catches the error. A test that has to call AWS for real (the AppSync
template evaluations run with `LMA_EVALUATE_APPSYNC=1`) carries
`@pytest.mark.real_aws`; tests using botocore's `Stubber` or moto need nothing.
Tests of the meeting assistant and the troubleshooting agent stand the Strands
SDK in with `scripts/testing/strands_stand_in.py`, which is held equal to every
name the code imports from `strands`. The local image builds
(`make docker-build-check`) do, so they are run manually. The integration tests
do too, and run on a nightly GitLab schedule against a long-lived stack —
`make integ-tests` remains the way to run them by hand, and
[Scheduled Integration Tests](scheduled-integration-tests.md) covers the
scheduled run and the one-time setup it needs.

To try a change against a realistic conversation without a real meeting, the
[synthetic meeting kit](../scripts/synthetic_meetings/README.md)
(`scripts/synthetic_meetings/run_meeting.py`) replays one of six scripted,
fictional meetings into a deployed stack, either through Kinesis (exact speaker
names, seconds for a whole meeting) or as Amazon Polly audio streamed to the
WebSocket transcriber (the real speech path), and deletes it afterwards.

To try a change in a real Google Meet meeting with a Virtual Participant,
[scripted meeting guests](../scripts/meeting_guest/README.md)
(`scripts/meeting_guest/`) join the meeting as one-off ECS tasks from the stack's
own Virtual Participant image, each speaking its own track, chatting and sharing
a slide, and `run_takes.py` runs whole simulated meetings from a storyboard,
consent step included, and reports what each one produced.

Line coverage is measured by `make test-coverage`, which is deliberately not part
of this pipeline — it reports numbers rather than enforcing a threshold, and runs
every suite. See [Test Coverage](test-coverage.md).

The GitLab pipeline additionally
runs the security review job on merge requests targeting `develop` — see
[Security Scanning](security-scanning.md).

## Customization Entry Points

| What to customize | How | Docs |
|-------------------|-----|------|
| LLM summary prompts | DynamoDB or admin UI | [Transcript Summarization](transcript-summarization.md) |
| Chat shortcut buttons | Admin UI | [Meeting Assistant](meeting-assistant.md) |
| MCP server integrations | Admin UI | [MCP Servers](mcp-servers.md) |
| Knowledge Base documents | S3 bucket or web crawling | [Meeting Assistant](meeting-assistant.md) |
| Bedrock Guardrails | CloudFormation parameter | [Meeting Assistant](meeting-assistant.md) |
| Transcript processing | Custom Lambda function | [Lambda Hook Functions](lambda-hook-functions.md) |
| Voice assistant prompts | DynamoDB or admin UI | [Nova Sonic 2 Setup](nova-sonic-setup.md) |

## Contributing

See [CONTRIBUTING.md](../CONTRIBUTING.md) for guidelines on reporting bugs, requesting features, and submitting pull requests.
