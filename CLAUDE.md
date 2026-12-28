# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Live Meeting Assistant (LMA) -- an AWS-based solution for real-time meeting transcription, AI-powered meeting assistance, and virtual meeting participation. Built on Amazon Transcribe, Amazon Bedrock, and the Strands Agents SDK. Current version is tracked in `./VERSION`.

## Build & Publish

**Prerequisites:** bash, node >=22.23.4 (required by astro 7.4 in the docs site; jsdom 30 in the UI test stack needs >=22.22.2; exact pin in `.nvmrc`, installed by `make setup-node`), npm, docker (running, with buildx; on a host without Docker set `LMA_IMAGE_BUILDER=remote` to build the images in AWS CodeBuild, see `docs/deployment-artifacts.md`), zip, python3, pip3, virtualenv, aws cli, sam cli (>=1.118.0, for `sam package`).

**AWS profile:** Always use `AWS_PROFILE=default` for build/deploy/test commands in this repo unless the user explicitly tells you otherwise. Other profiles (e.g. `bedrock`) point at unrelated accounts and will fail with `AccessDenied` on S3/CloudFormation.

**Full build and publish to S3:**
```bash
./publish.sh <cfn_bucket_basename> <cfn_prefix> <region> [public] [govcloud]
```
This validates dependencies, builds all stacks (the container images, including the AI stack's Lambda functions, the remaining Lambda zips and the npm bundles; no `sam build` runs), uploads artifacts to S3, and outputs CloudFormation deploy URLs. Deployment takes 35-40 minutes via CloudFormation. To build and deploy a dev stack from the working tree in one step, run `lma deploy --from-code .` (or `make remote-deploy`, below); see `docs/deployment-artifacts.md` for what the publish builds. `govcloud` (always on in a `us-gov-` Region) also writes the AWS GovCloud (US) templates, `lma-main-govcloud.yaml`; see `docs/govcloud-deployment.md`.

**AI stack** (in `lma-ai-stack/`): its Python Lambda functions are container images (and a few zips)
that `lma publish` builds (`lib/lma_sdk/lma_sdk/_core/lambda_build.py`), so the old SAM targets of
`lma-ai-stack/Makefile` (`make build`, `package`, `deploy`, `publish`, `release` and
`test-local-invoke-default`) now stop with an error pointing to `lma deploy --from-code .`. Instead:
- deploy or update a dev stack with `lma deploy --from-code .` from the repository root (or `make remote-deploy`);
- run the Lambda unit tests with `make test-lambdas` and the template and API contract tests with `make test-ai-stack`,
  both from the repository root;
- `make install` in `lma-ai-stack/` still sets up the venvs and npm dependencies its `lint-*` targets use, and
  `make ui-bundle` builds the web UI zip the publish uploads.

**UI** (in `lma-ai-stack/source/ui/`):
```bash
npm install && npm start    # local dev server
npm run build               # production build
npm test                    # vitest tests
```

**WebSocket server** (in `lma-websocket-transcriber-stack/source/app/`):
```bash
npm install && npm run build   # TypeScript build
npm test                       # build + node --test on dist/**/*.test.js
```

**ASR MicroVM runtime** (in `lma-asr-microvm-stack/source/`):
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q   # no model weights needed (backends are injected)
.venv/bin/ruff check .
```

**Local mode** (the LMA REST and realtime APIs on `127.0.0.1`, against the AWS Emulator; see `docs/local-mode.md`):
```bash
make local-api          # bootstrap local tables, then serve on 127.0.0.1:8787 (LMA_LOCAL_AUTH=dev for local tokens)
make test-local-mode    # unit tests; the emulator smoke test runs when aws-emulator is installed
```

**Virtual Participant** (in `lma-virtual-participant-stack/backend/`):
```bash
npm install && npm run build   # TypeScript build
npm test                       # node:test unit tests
```
Its CloudFormation/entrypoint tests are Python:
```bash
python3 -m pytest lma-virtual-participant-stack/test/
```

## Linting

Makefile targets in `lma-ai-stack/`:
- `make lint-cfn-lint` -- CloudFormation template lint
- `make lint-yamllint` -- YAML lint
- `make lint-pylint` -- Python lint (100 char lines, see `.pylintrc`)
- `make lint-mypy` -- Python type checking
- `make lint-bandit` -- Python security scanning
- `make lint-validate` -- SAM template validation

JavaScript/TypeScript uses ESLint (airbnb-base) + Prettier (120 char lines, single quotes, trailing commas). Config in `lma-ai-stack/.eslintrc.json` and `.prettierrc`.

Python uses Black (formatter), Flake8, Pylint (100 char lines). Config in `lma-ai-stack/.pylintrc` and `.flake8`.

## Testing: let CI run the full suites

The `Lint and unit tests` check (`.github/workflows/code-checks.yml`, mirrored by
the `code_checks` job in `.gitlab-ci.yml`) runs on every pull request and on every
push to `develop` and `main`; the push runs are the authoritative full run. The
workflow file is the source of truth for what it covers; today that is cfn-lint,
ruff (over the Lambda functions, the Lambda layers, `scripts/pr_review`,
`scripts/ci`, the demo recorder and the ASR runtime), the UI lint and vitest,
`tsc`/eslint, and the SDK, CLI, Lambda, VP, VP-template, AI-stack, ASR,
integ-plumbing, advisory-review, demo-recorder, CI step-selection, transcriber and
browser-extension suites.

**On a pull request, CI runs only the steps the change needs.**
`scripts/ci/changed_areas.py` (tests in `scripts/ci/test_changed_areas.py`, run by
`make test-ci-tooling`) maps the changed files to areas and each step to the areas
it builds, tests or reads; skipped steps show as skipped and the job summary says
why each step ran. Both platforms call it. A change to the CI configuration, the
Makefile, `.nvmrc`, a root lockfile, `lma-ai-stack/` tool configuration, or any
path no rule classifies runs everything; pushes to `develop` and `main` always
run everything. When a test starts reading a file from another stack, add the
read to `EXTRA_RULES` in that script, or the reading suite will not run on a PR
that changes only that file (the next `develop` push would still catch it).

**Do not wait for, or re-run, what a change cannot affect.** When nothing a
check covers changed since a head that passed it — the common cases are a
CHANGELOG conflict resolution and a docs-only fix — the earlier code head's
passing run is the evidence: the change is ready to merge once the new head's
required check reports (on a docs-only head it usually runs only a few short
suites). Do not
re-run CI, do not ask for a fresh AI review (on a docs-only push it posts a
carry-over comment instead of calling the model; see
`.claude/skills/pr-review-ci/SKILL.md`), and do not run an integration deploy (see
`.claude/skills/integ-tests/SKILL.md` for when one is needed). `develop` pushes and the
nightly integration run cover everything afterwards.

When a change is going to a PR anyway:

- **Do not run those suites locally in full** before pushing, and do not re-run
  them on `develop` after a merge. Both repeat work CI is about to do.
- **Do run the specific tests for the code you changed** (one test file, or
  `pytest <path>`, after a build if the suite needs one). Seconds of local
  checking avoids a failed CI round of several minutes, and each push after a
  PR is reviewed triggers another paid advisory review.
- **Batch fixes into one push** rather than pushing after each small change.

Still verify locally whatever CI does not cover: `make docker-build-check*`
(needs Docker), the integration suite (`integ-tests/`, needs a live stack),
mypy and bandit, `pip install -r` for requirements files CI never installs, and
`npm ci` for the browser extension (CI's build path uses `npm install`, which
hides a missing lockfile entry). See `.claude/skills/dependabot-prs/SKILL.md` for the
dependency-specific gaps.

`make lint-python` runs `ruff --fix` and `ruff format` in place. Check
`git status` afterwards so unrelated reformatting does not ride along in a PR.

**On a shared host, run heavy work on the remote runner.** Where the
`lma-remote-runner` stack is deployed (`docs/remote-runner.md`), full suites, `make
docker-build-check*`, publishes and `lma deploy --from-code` deploys go to
CodeBuild in that account instead of this host: `make remote
TARGET="<make targets>"` runs them with no AWS credentials, as CI does, and `make
remote-deploy STACK=<name> PREFIX=<prefix> [ADMIN_EMAIL=<email>]` builds and starts
the deploy remotely, then waits for CloudFormation from here (without `lma deploy
--wait`'s retry of a MicroVM image that did not stabilize; add `REMOTE_ARGS=
--remote-wait` to keep it). Setup, exit codes and cost are in that page. The rules above still decide what to run at
all; the runner only changes where it runs.

## Architecture

**Nested CloudFormation stacks** orchestrated by `lma-main.yaml`:

| Stack | Purpose | Language |
|-------|---------|----------|
| `lma-ai-stack/` | Core stack: Lambda functions, the LMA REST API and realtime WebSocket API (API Gateway), Cognito auth, DynamoDB, UI (React/CloudFront) | Python (Lambdas), React (UI) |
| `lma-websocket-transcriber-stack/` | WebSocket server on ECS Fargate ingesting stereo audio, streaming to Amazon Transcribe, writing to Kinesis | TypeScript/Fastify |
| `lma-virtual-participant-stack/` | Headless CloakBrowser/Chromium (Playwright) on ECS Fargate joining meetings, optional voice assistant + avatar | TypeScript |
| `lma-asr-microvm-stack/` | On-demand streaming ASR + speaker diarization on Lambda MicroVMs, an alternative to Amazon Transcribe (the default engine) that an admin selects per meeting source; deployed by default where Lambda MicroVMs are available | Python (sherpa-onnx) |
| `lma-vpc-stack/` | VPC networking, security groups, NAT gateways | CloudFormation |
| `lma-meetingassist-setup-stack/` | Meeting assistant configuration | CloudFormation |
| `lma-bedrockkb-stack/` | Bedrock Knowledge Base setup | CloudFormation |
| `lma-cognito-stack/` | Cognito user pool and identity pool | CloudFormation |
| `lma-llm-template-setup-stack/` | LLM prompt templates stored in DynamoDB | CloudFormation |
| `lma-chat-button-config-stack/` | Chat UI button configuration | CloudFormation |
| `lma-nova-sonic-config-stack/` | Nova Sonic voice assistant config | CloudFormation |

**Data flow:** Browser audio -> WebSocket server (Fargate) -> speech engine (Amazon Transcribe by default, or an ASR MicroVM) -> Kinesis Data Stream -> Call Event Processor Lambda (Strands Agents SDK) -> DynamoDB + realtime WebSocket API (API Gateway, live updates) -> React UI.

The speech engine is pluggable. By default meetings are transcribed by Amazon Transcribe: the Transcription Engine section of the Configuration page ships with every meeting source on it. `EnableMicrovmAsr` defaults to `true`, so the ASR stack is deployed in Regions with AWS Lambda MicroVMs, and an admin can move a meeting source onto an ASR MicroVM (one per meeting, one WebSocket session per audio channel), which returns text and speaker labels together. Amazon Transcribe is also the fallback where the ASR stack is not deployed or a MicroVM cannot start. Both engines emit identical `ADD_TRANSCRIPT_SEGMENT` events, so nothing downstream of Kinesis is engine-aware. See `docs/microvm-asr.md`.

**Key source locations:**
- Lambda functions: `lma-ai-stack/source/lambda_functions/` (19 functions)
- LMA API definition: `lma-ai-stack/source/api/` (`schema.graphql`, `role-matrix.json`); routes in `lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json`; the client-facing REST and realtime protocol is documented in `docs/api-and-realtime.md`
- React UI: `lma-ai-stack/source/ui/`
- Lambda layers: `lma-ai-stack/source/lambda_layers/`
- CloudFormation templates: `lma-ai-stack/deployment/`

**Meeting Assistant** uses the Strands Agents SDK with Amazon Bedrock. It supports built-in tools (transcript search, web search, document search, meeting history), MCP server integration for external tools, and Bedrock Guardrails. Customization is done via DynamoDB-stored LLM prompt templates and chat button configs.

## Documentation

Full documentation lives in `./docs/` with the master entry point at `docs/INDEX.md`. Scattered .md files in stack subdirectories are redirect stubs pointing to the consolidated docs.

## Git Workflow

- `main` branch: releases
- `develop` branch: active development (default PR target)
- `staging` branch: integration branch for large platform changes; they are integration- and upgrade-tested there before a staging → develop pull request
- Feature branches: `feature/` prefix
- Release branches: `release/` prefix

## Security Disclosure Hygiene

<EXTREMELY_IMPORTANT>
> **Mandatory for every change in this repository.**

This repository is **public**: `aws-samples` on GitHub is the primary, and the
GitLab remote is an internal mirror of it. Commit messages, PR/MR titles and
bodies, branch names, CHANGELOG entries, release notes and code comments are
all public and permanent.

**Never describe a security weakness in any of them.** This applies to the
weakness being fixed, to one being hardened against, and to anything removed
or restricted. Specifically, never write:

- What an attacker could do, or how ("any authenticated user can…", "allows
  forged tokens", "unsanitized input reaches…", "privilege escalation via…").
- The precondition or entry point that makes something reachable.
- Which versions or deployment configurations are affected.
- Severity or flaw-class vocabulary (`CRITICAL`, `RCE`, `XSS`, `CVE`,
  `vulnerability`, `exploit`, `bypass`, `injection`, `unauthenticated`) **used
  to characterise a defect in this repository**. The same words in their
  ordinary senses are fine — a cache bypass, a dependency `CVE` bump, prompt
  injection as a product concern, Teams' own lobby-bypass setting.
- Links to internal findings, threat-model IDs, scanner issue IDs, or tickets
  whose contents describe the weakness.

The same rule applies to every other artifact this repository publishes: files
under `docs/` (built into the public documentation site), `threat-modeling/`,
GitHub issue titles, comments and closing references, GitHub release notes and
tag messages, `.github/workflows/` step and job names, and suppression
rationale wherever it lives — `reason:` fields in cfn-nag/checkov metadata,
`# nosec`, `# noqa` and `# nosemgrep` comments, and `suppressionReason` entries
in `.srt/suppressions.json`. Suppression rationale is expected to explain why a
finding does not apply to the code as it stands; write it as a statement about
the code, not as an analysis of what would otherwise be reachable.

**Write the change, not the weakness.** Describe the new behaviour in neutral,
forward-looking engineering terms — name the control that is now in place,
never the gap it closes. Well-formed subjects look like:

- `feat(<scope>): require signed capability tokens for access`
- `feat(<scope>): sanitize rendered output before insertion`
- `feat(<scope>): restrict management operations to the Admin group`
- `chore(<scope>): narrow Content-Security-Policy directives`

A subject is malformed if, after the change has shipped, a reader of it still
knows what used to be possible. Anything of the shape *"fix: \<flaw class\> —
\<what it allowed\>"*, or that names a control together with the consequence of
its absence ("…, current one allows …", "…, prevents …"), fails the rule
however it is worded. Do not illustrate the rule with a specific bad example
drawn from this repository: a paired "don't write / write instead" example is
itself a disclosure.

Tests follow the same rule: name them for the invariant they assert —
`test_rejects_token_with_invalid_signature` — not for the attack that motivated
them (`test_auth_bypass`). Keep the `test_` prefix pytest requires. A name that
states what the code now guarantees is fine even if it contains a word from the
list above (`test_unauthenticated_user_rejected` is a good name).

Detailed findings, exploitability analysis and remediation write-ups belong in
an internal Taskei task — **not** in this repo. That includes `.srt/` and
`.dsr/`: their tracked files are committed to this public repository, not
internal scratch space.

Where a **security-motivated** behaviour change needs a CHANGELOG entry,
describe the new behaviour and any migration step rather than the prior
shortcoming. This does not change how ordinary bug fixes are written —
`### Fixed` entries still lead with the user-visible symptom and a sentence of
cause, as `.claude/skills/prepare-changelog/SKILL.md` requires.

**This is about wording, not about withholding.** If users must act — rotate a
credential, redeploy, change a stack parameter, or stop relying on a setting —
say so plainly in the CHANGELOG and the release notes, in terms of the action
required and the behaviour that changed. Where the impact genuinely cannot be
conveyed without describing the weakness, do not water the entry down: raise it
through the channel in
[CONTRIBUTING.md](CONTRIBUTING.md#security-issue-notifications) (AWS/Amazon
Security) and publish a GitHub Security Advisory or AWS security bulletin, then
link that advisory from the CHANGELOG. An advisory published through those
channels is the one place where the weakness is described on purpose; silence
is never an acceptable substitute for one.
</EXTREMELY_IMPORTANT>

## Skill Files

Project-specific coding patterns, checklists, and review workflows live in
`.claude/skills/`, one directory per skill: `.claude/skills/<name>/SKILL.md`,
opening with `name` (equal to the directory name) and `description` front
matter. Claude Code and Cline register them as skills from there, so each can
be invoked as `/<name>`; `.agents/skills` is a symlink to the same directory
for assistants that look there, and there is no other copy.
`scripts/tests/test_skill_format.py` checks the layout. Consult the relevant
skill whenever a task touches the corresponding domain — these conventions
take precedence over generic patterns.

| Skill File | When to Use |
|------------|-------------|
| `.claude/skills/backend-lambda/SKILL.md` | Writing Python Lambda handlers in `lma-ai-stack/source/lambda_functions/` |
| `.claude/skills/frontend-ui/SKILL.md` | React / Cloudscape UI changes in `lma-ai-stack/source/ui/` |
| `.claude/skills/infrastructure/SKILL.md` | CloudFormation / SAM templates, nested stacks, GovCloud rules |
| `.claude/skills/code-review/SKILL.md` | Pre-commit self-review checklist for your own changes |
| `.claude/skills/pr-review/SKILL.md` | Reviewing a GitHub PR or GitLab MR at a URL (e.g. `review <url>`) |
| `.claude/skills/pr-review-ci/SKILL.md` | The unattended (CI) variant of the above, run by `scripts/pr_review/ai_pr_review.py`. Read it alongside `pr-review` when changing either, and before changing what an automated review may publish |
| `.claude/skills/dependabot-prs/SKILL.md` | Triaging, verifying and merging Dependabot dependency PRs |
| `.claude/skills/prepare-changelog/SKILL.md` | Writing or updating CHANGELOG entries for a release |
| `.claude/skills/integ-tests/SKILL.md` | Running end-to-end integration tests against a live deployed stack (`make integ-tests`) |
| `.claude/skills/asr-benchmark/SKILL.md` | Comparing ASR model bundles and Amazon Transcribe on a dev stack for cost and transcript quality (`make asr-benchmark`) |
| `.claude/skills/product-demo/SKILL.md` | Recording a narrated product demo video of the web UI against a deployed stack (`scripts/ux_recorder.py`, `make ux-record-deps`) |
| `.claude/skills/run-security-tests/SKILL.md` | Running the live access tests, the OWASP ZAP scan or the whole security set against a stack (`make stacktest-rbac`, `make stacktest-zap`, `make security-results`), and where their results may go |
| `.claude/skills/curate-security-results/SKILL.md` | Writing and checking the counts-only security test snapshot committed for each release (`make security-results SNAPSHOT=1`, `make security-snapshot`, `security/test-results/<version>/`) |
| `.claude/skills/srt-security-scan/SKILL.md` | Running the SRT static security scan (`make srt-setup`, `make srt-scan`), reproducing the `srt_security_review` GitLab job, and fixing or suppressing what it reports in `.srt/suppressions.json` |
| `.claude/skills/fix-single-issue/SKILL.md` | `fix #<number>`: one GitHub issue end to end — branch from `develop`, fix with unit and integration tests, PR, wait for `Lint and unit tests` and the advisory AI review; when asked to merge, squash-merge, sync GitLab `develop` and comment on the issue |
| `.claude/skills/test-upgrade/SKILL.md` | Validating an in-place CloudFormation update of a stack from one LMA release (or local code) to another, and recovering a failed update or rollback |
| `.claude/skills/agent-capability-review/SKILL.md` | Auditing what each model in LMA can read, receive and send or show, from the code, before a release or when an agent, tool, MCP integration or model-output renderer lands; findings stay private |
| `.claude/skills/prep-develop-for-release/SKILL.md` | Preparing `develop` for a release: stamping the version, pruning and cutting the CHANGELOG section, the solution profile review, the security snapshot and the release pull request |
| `.claude/skills/release/SKILL.md` | Releasing a prepared `develop` with `make release`: merge to `main`, tag, publish to every release Region, verify, GitHub Release, docs deploy and the next development version (see `docs/release-runbook.md`) |
| `.claude/skills/release-validation/SKILL.md` | `validate the release` / `validate <x.y.z>` / `run all the tests`: every test tier (CI evidence and the local-only checks, the integration suites with every opt-in suite, live meetings, the upgrade from the previous release, security, the AWS Continuum penetration test when the owner says yes, the security snapshot, ASR, load, clients, post-publish) in order, and the local validation record |

When asked to `review <PR/MR URL>`, follow `.claude/skills/pr-review/SKILL.md` and
produce a structured review answering the six questions (good PR / safe /
good UX / no security issues / well documented / safe to merge).
