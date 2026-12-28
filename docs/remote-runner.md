---
title: "Remote Runner"
deployment: [cloud]
---

<!--
Copyright (c) 2025 Amazon.com
This file is licensed under the MIT-0 License.
See the LICENSE file in the project root for full license information.
-->

# Remote Runner

The remote runner runs CPU-heavy developer work on AWS CodeBuild in a development
account instead of on the machine you are working on: test suites, lint, Docker
and SAM builds, and whole `lma deploy --from-code` and publish runs. It exists
because a shared development host saturates when several sessions build and test
at once (concurrent `sam build` runs then fail with Docker read timeouts). The
sessions themselves are light; the commands they start are not. CodeBuild compute
is on demand and costs money only while a build runs.

It is a port of the remote gate runner in the
[GenAI IDP Accelerator](https://github.com/aws-solutions-library-samples/accelerated-intelligent-document-processing-on-aws)
repository, extended with a deploy mode. It is developer tooling: no LMA template
refers to it. The GitLab nightly's publish runs on its deploy project, because
the GitLab runners cannot run Docker (see
[The publish in CodeBuild](scheduled-integration-tests.md#the-publish-in-codebuild)):
`scripts/ci/gitlab_remote_run.sh` configures the client from the job's own
credentials (`configure --account auto --create-if-missing`, which creates this
stack in an account that lacks it and never updates an existing one) and runs
`lma publish` remotely.

| Piece | Path |
|---|---|
| Client | `scripts/remote_run.py` (`make remote`, `make remote-deploy`) |
| Build script (runs inside CodeBuild) | `scripts/ci/remote_runner_build.sh` |
| CloudFormation template | `scripts/ci/cfn/remote-runner.yml` |
| Unit tests | `scripts/ci/test_remote_runner.py` (run by `make test-ci-tooling`) |

## The two modes

**Gate mode** runs a make target or any command from your working tree with no AWS
credentials in its environment, as GitHub CI does. Use it for full suites, lint,
`make docker-build-check*` and anything else that needs only the source tree and
the internet.

**Deploy mode** runs `lma deploy --from-code .` (or, after `--`, any command, such
as `lma publish` or `./publish.sh`) with a CodeBuild service role that can deploy
LMA stacks in the development account. The SAM build, the npm builds and the
artifact uploads all happen in CodeBuild. By default the build ends as soon as
CloudFormation has accepted the stack operation, and the client then waits for the
stack from your machine with the `default` profile. That wait is a few API calls a
minute, so the 35-40 minutes CloudFormation takes are not billed as build time.

The two modes run on two CodeBuild projects with two different roles, so a gate
command never runs with deployment credentials. The build script also refuses an
upload whose recorded mode is not the project's own.

## Using it

The client needs Python 3.10 or later with `boto3` as `python3` on `PATH` (the
`make` targets call `python3` directly), and the `default` profile set up for the
account that holds the stack.

```bash
# Once per host: record the account and read the stack's outputs.
python3 scripts/remote_run.py configure --account <dev account id> --region us-west-2

# Gate mode: one or more make targets, with their arguments.
make remote TARGET="test-ui-force"
make remote TARGET="setup-npm lint-typescript test-vp"
make remote TARGET="docker-build-check-all"

# Gate mode: any command, and client options.
python3 scripts/remote_run.py run -- python3 -m pytest lma-ai-stack/test -q
make remote TARGET="test-lambdas" REMOTE_ARGS="--compute-type BUILD_GENERAL1_XLARGE"

# Deploy mode: create or update a stack from this working tree.
make remote-deploy STACK=LMA-Dev PREFIX=lma-dev ADMIN_EMAIL=you@example.com
make remote-deploy STACK=LMA-Dev PREFIX=lma-dev REGION=us-east-1
python3 scripts/remote_run.py deploy --stack-name LMA-Dev --prefix lma-dev \
  -p InstallDemoMode=true -- --clean-build --fail-if-unchanged

# Deploy mode: deploy another worktree (another branch, an older release) with
# this checkout's client. Keep stack names to 25 characters, LMA's own limit.
python3 scripts/remote_run.py deploy --repo ../LMA-staging-wt \
  --stack-name LMA-Stg-Example --prefix lma-stg-example --admin-email you@example.com

# Deploy mode: any other command with the deploy role.
python3 scripts/remote_run.py deploy -- \
  lma publish --bucket-basename <bucket> --prefix <prefix> --region us-west-2
```

Every target in a gate run starts from a fresh environment that has run `make
setup-python setup-cli-dev`. Targets that need npm dependencies install them
themselves (`test-ui` and `lint-ui` run `npm ci`); for the others name
`setup-npm` first, as in the second example.

The client works from any worktree: it packages the worktree it is run in, or the
one `--repo` names. Each run gets its own run id, its own keys in the staging
bucket, its own build and its own output directory, so sessions can use it at the
same time with nothing shared between them. Each project allows 20 concurrent
builds; a build past that queues, the client prints a line saying so once it has
waited 30 seconds, and CodeBuild ends a build still queued after 30 minutes. That
is never a verdict: the client exits 124 if CodeBuild reports the build as timed
out and 125 if it reports it as failed (which of the two it reports for a queue
timeout has not been observed).

`--from-code` deploys still need their own `--prefix` per checkout (two checkouts
that share `lma/<VERSION>/` overwrite each other's artifacts, remotely as
locally). Remote builds do not share a machine, so the rule that two local
`lma deploy --from-code` builds must not overlap (both register QEMU emulators
host-wide) does not apply to them.

The log streams to stdout as the build writes it. When the build ends, the result
files (`exit_code`, `phases.tsv` with the time each setup phase took, every
`test-reports/` and `coverage/` directory and every coverage or JUnit XML file) are
downloaded into `scratch/remote-runs/<run id>/` of the worktree. `scratch/` is
ignored by git, so a later run does not upload them.

### Exit codes

The client's exit status is the remote command's exit status, read from the
`exit_code` file the build writes after the command returns. Only that file is a
verdict. On every other exit the client prints a line ending "this is not a verdict
on the command" and exits with one of these instead:

| Exit | Meaning |
|---|---|
| 2 | A failure before anything was uploaded: no configuration file, credentials for another account, an upstream ref this checkout does not have, a tree that packs past 1 GiB, nothing to run, or a malformed option |
| 123 | The client itself failed: an AWS call failed after botocore's standard retries, or an unexpected error, whose traceback it prints. A build already started is stopped |
| 124 | The build timed out (CodeBuild's timeout, or the client's own deadline 45 minutes after it, which allows 30 minutes of queueing and 15 for the log tail, when it stops the build), or, in deploy mode, the stack was still in progress after `--stack-wait-minutes` (120 by default; the stack operation continues) |
| 125 | The build ended without running the command to completion: the environment could not be built (`failed_in` and the log name the phase), or the build failed some other way, including a queue timeout CodeBuild reports as failed |
| 130 | The build was stopped, or you interrupted the client, which stops it. Interrupting the stack wait does not stop the stack operation |

A deploy to a stack that already has an operation in progress is refused before
anything is built (exit 2). A deploy that waits from here exits 0 when the stack ends in `CREATE_COMPLETE` or
`UPDATE_COMPLETE` (including a deploy that found nothing to change), and 1 when it
ends in any other state, after printing the stack's most recent failed events. A
command that itself exits with one of the numbers above is still reported as that
number; the absence of the "not a verdict" line tells the two apart. `make` reports
any failing recipe as 2, so run `python3 scripts/remote_run.py` directly when you
need the exact code.

Credentials come from the `default` profile (`--profile` at configure time). The
client removes `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN`
from its own environment first, because ambient credentials outrank a named
profile, and it refuses to upload anything unless `sts get-caller-identity` returns
the account the configuration names.

## What is uploaded

The client uploads one zip under `sources/<run id>/` in the staging bucket:

- `worktree.tar.gz` holds exactly the files `git ls-files` lists that are present,
  plus the untracked files git does not ignore (`git ls-files --others
  --exclude-standard`). Anything gitignored is left out, and paths under `.git`,
  `.venv`, `.aws-sam` or any `node_modules` are never packaged. The tarball is
  deterministic (sorted members, owner 0:0, modes 0755 or 0644 by the executable
  bit, one mtime, no gzip timestamp). A full LMA checkout packs to about 71 MiB.
- `history.bundle` is a git bundle of the commits reachable from HEAD and not from
  `github/develop`, present only when there are any. The build clones the public
  repository and fetches it, so commands that read history see your commits.
- `meta.json` records HEAD, the branch name, whether the tree is dirty, the mode,
  the Region, the command, any `--env` variables (written to the bucket and the
  build's environment as given, so never pass a credential this way), and every
  path HEAD or the index holds that was not uploaded (deleted files, `git rm`, the
  old names of `git mv`), which the build removes.
- `remote_runner_build.sh` is the client's copy of the build script, so an older
  branch runs the same way as a current one.

In deploy mode the build stages the whole uploaded tree (`git add -A`) before the
command runs. LMA's build-script stacks bundle their sources with `git ls-files`,
and `lma deploy --from-code` refuses (or, with `--allow-untracked`, silently
leaves out) untracked files; staging makes a remote deploy include the new files
you have not added yet. A local `lma deploy` would refuse the same tree until you
ran `git add`.

## What the build does

Both projects run `scripts/ci/remote_runner_build.sh` as root in
`public.ecr.aws/docker/library/python:3.13-bookworm`, the image the GitLab
`code_checks` job runs in, on x86_64 Linux. The phases, each timed in
`phases.tsv`:

1. **Toolchain.** `make`, `git`, `curl`, `jq`, `zip` and `xz` from Debian,
   Docker 27.5.1 as static binaries and the buildx plugin 0.39.1, each checked
   against a pinned SHA-256. A publish builds every container image and Lambda
   package it ships with `docker buildx` on this Docker and needs nothing more:
   no publish runs `sam build`, and the arm64 Lambda images need no emulation
   (see below). The Docker daemon runs in CodeBuild's privileged mode with its data root on the build's
   source volume, because overlay2 cannot stack on the container's own overlay
   root filesystem.
2. **Checkout.** A blobless clone of the public repository, the bundle fetched
   into it, HEAD checked out on your branch name, then the tarball extracted over
   it and the deleted paths removed.
3. **Node.js** at the version `.nvmrc` pins, from nodejs.org, checked against the
   SHA-256 that nodejs.org publishes for that release (`SHASUMS256.txt`, fetched
   over TLS from the same origin). Reading the version from `.nvmrc` keeps the
   runner in step with CI without an edit to the script; the cost is that the
   checksum is only as trustworthy as nodejs.org itself, as it is for
   `actions/setup-node`.
4. **Python environment.** The SAM CLI (1.172.1) and AWS CLI (1.46.3, from PyPI)
   in a separate virtual environment, then `make setup-python setup-cli-dev`, the
   same two targets both CIs run.
5. **The command.** In gate mode every `AWS_*` and `CODEBUILD_*` variable is
   removed from its environment, so it sees no credentials and no Region, as in
   GitHub CI. That is how the environment is set up, not an isolation control; what
   the gate project is allowed to do is set by its role, which can only write logs,
   read uploaded sources and write run results. In deploy mode the role's credentials
   are kept, `AWS_REGION` and `AWS_DEFAULT_REGION` are set to the Region the client
   asked for, and `AWS_PROFILE` is removed.
6. **Results** copied to the artifact directory, which CodeBuild uploads to
   `runs/<run id>/results/` even when the command failed.

The deploy project is x86_64. The publish it runs builds every container image the
release ships, on the build's own Docker (`lma publish`'s default image builder
finds it, so nothing is sent to the publish's separate CodeBuild image builder): the
WebSocket transcriber and Virtual Participant images for `linux/amd64`, and the AI
stack's Lambda images and zips for `linux/arm64` or `linux/amd64` per function. Each
step of a Lambda image that runs code runs in the base image on the build host's own
platform, and the arm64 image's last stage only copies files, so building it on
x86_64 needs no QEMU ([Deployment artifacts](deployment-artifacts.md)). Nothing here
needs an arm64 compute type.

## The stack

`scripts/ci/cfn/remote-runner.yml`, deployed once per development account and
Region as `lma-remote-runner` with `CAPABILITY_NAMED_IAM`:

```bash
AWS_PROFILE=default aws cloudformation deploy --stack-name lma-remote-runner \
  --template-file scripts/ci/cfn/remote-runner.yml \
  --capabilities CAPABILITY_NAMED_IAM --region us-west-2
```

Unset `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` first
if your shell has them for another account. Every name it creates starts with
`lma-remote-runner`:

| Resource | Name | Notes |
|---|---|---|
| CodeBuild project | `lma-remote-runner-gate` | Privileged Linux container, default compute `BUILD_GENERAL1_LARGE`, 120-minute timeout, 20 concurrent builds, no webhook, no build badge |
| CodeBuild project | `lma-remote-runner-deploy` | The same, default compute `BUILD_GENERAL1_XLARGE`, 180-minute timeout (the client's default for deploy runs) |
| Service role | `lma-remote-runner-gate-<region>` | Trusted only by CodeBuild for the gate project in this account. Writes its log group, reads `sources/*`, writes `runs/*`, reads the bucket's ACL and location. Nothing else |
| Service role | `lma-remote-runner-deploy-<region>` | Trusted only by CodeBuild for the deploy project. The same, plus the deploy policy described below |
| Managed policies | `lma-remote-runner-base-<region>`, `lma-remote-runner-deploy-<region>` | |
| Staging bucket | `lma-remote-runner-<account>-<region>` | SSE-S3 default encryption, all four Block Public Access settings on, bucket-owner-enforced ownership, a policy that denies any request not made over TLS, and a lifecycle rule that deletes every object after 3 days |
| Log group | `lma-remote-runner-builds` | 14-day retention |

Parameters: `GateComputeType`, `DeployComputeType`, `BuildImage`,
`UpstreamRepositoryUrl`, `PermissionsBoundaryArn` (set as the permissions boundary
of both roles, for accounts that require one), `ObjectExpirationDays`,
`LogRetentionDays` and `ConcurrentBuildLimit`.

Nothing in the stack listens on a network. Builds start only from
`codebuild:StartBuild` calls made with credentials in the account; the projects
have no webhook, no build badge and no source provider other than S3, and the
bucket has no public or cross-account grant.

### How broad the deploy role is

A from-code deploy creates the whole LMA stack set with the caller's own
credentials (`lma deploy` passes no CloudFormation service role), so the deploy
role holds the control-plane actions of every service an LMA template creates
resources in: API Gateway, Application Auto Scaling, AppSync (to delete it on an update from 0.4.x), EC2 Auto Scaling,
Amazon Bedrock and Bedrock AgentCore, CloudFormation, CloudFront, CloudWatch and
CloudWatch Logs, CodeBuild, Amazon Cognito, DynamoDB, EC2 (including VPCs),
ECR, ECS, Elastic Load Balancing, EventBridge and EventBridge Scheduler, Kinesis,
KMS, Lambda, S3 and S3 Vectors, Secrets Manager, SNS, SQS, Systems Manager, Step
Functions, Amazon Transcribe and X-Ray, each as `<service>:*` on every resource.
It also holds IAM role, policy, instance profile and OIDC provider management and
`iam:PassRole` on every role, because the LMA templates create the roles their
Lambda functions, ECS tasks and other services assume.

That breadth is equivalent to administrator access to the account, and the stack
is designed for development accounts only. Two deny statements keep routine
mistakes away from things a deploy never needs: IAM users, groups, access keys,
login profiles, MFA devices, SAML providers, server certificates, account settings
and AWS Organizations, and the `lma-remote-runner` stack itself, its CodeBuild
projects' configuration, webhooks, visibility and resource policies, its roles and
policies, and the staging bucket's policy, ACL, ownership, public access block,
versioning, encryption and lifecycle. They are guard rails, not a reduction of the
role's breadth.

Operating requirements:

- Deploy the stack only in a development account.
- Grant `codebuild:StartBuild` on `lma-remote-runner-deploy` only to principals
  that already hold administrator access in that account. A build runs the build
  script its client uploads, so starting a build is using the role.
- Set `PermissionsBoundaryArn` where the account uses a boundary policy; it is
  applied to both roles.

## Measurements

Measured on 2026-12-23 in us-west-2 against `develop` at commit 45b9a3a43, with
the shared development host (32 vCPU) at a load average of 25 to 40. Each figure
is one run. CodeBuild bills by the minute, rounded up, at the us-west-2 on-demand
Linux rates from the public price list ($0.02 a minute for
`BUILD_GENERAL1_LARGE`, $0.0798 for `BUILD_GENERAL1_XLARGE`); the S3, CloudWatch
Logs and API charges of a run are fractions of a cent.

### Gate mode: the UI test suite

`make remote TARGET="test-ui-force"`: `npm ci` and all 207 vitest files of the
React UI, 3411 tests, all passed.

| | Value |
|---|---|
| Compute type | `BUILD_GENERAL1_LARGE` (8 vCPU, 15 GB) |
| Queue and provisioning | 15 s |
| Setup (toolchain 10 s, checkout 6 s, Node.js 2 s, Python environment 66 s) | 84 s |
| The command (vitest reported 126 s of it) | 137 s |
| Build time, billed | 3 min 59 s, billed as 4 min: $0.08 |
| Wall-clock at the client, upload and log tail included | 4 min 23 s |
| CPU time the client used on this host | 6 s |

### Gate mode: the CI tooling tests

`make remote TARGET="test-ci-tooling"` (`pytest scripts/ci`, the step selection's
and this runner's own tests) on `BUILD_GENERAL1_LARGE`: passed, 1.9 minutes from
start, billed as 2 minutes ($0.04). Most of it is the setup phases.

### Gate mode: both container images

`make remote TARGET="docker-build-check-all"`: the WebSocket transcriber image and
the Virtual Participant image, built by the gate project's own Docker daemon as the
in-stack CodeBuild projects build them. Both built.

| | Value |
|---|---|
| Compute type | `BUILD_GENERAL1_LARGE` |
| Setup (toolchain 9 s, checkout 6 s, Node.js 2 s, Python environment 61 s) | 78 s |
| The command | 497 s |
| Build time, billed | 9 min 52 s, billed as 10 min: $0.20 |
| Wall-clock at the client | 10 min 13 s |

### Deploy mode: new stacks from `develop`

Four from-code deploy builds created throwaway stacks from a clean worktree of
`develop` (commits 45b9a3a43 and 358bdb6e4, which differ only in Virtual
Participant code) with `python3 scripts/remote_run.py deploy --repo <worktree>
--stack-name <name> --prefix <prefix> --admin-email <email>`, every parameter at
its default. All ran on `BUILD_GENERAL1_XLARGE` (36 vCPU, 72 GB).

| | Value |
|---|---|
| Queue and provisioning | 13-14 s |
| Setup (toolchain 11 s, checkout 6-7 s, Node.js 2 s, Python environment 65-66 s) | 85 s |
| `lma deploy --from-code .` up to the create call: every stack built and uploaded (the AI stack's SAM build 103-105 s, the transcriber stack 37 s) | 169-172 s |
| The same, when SAM lost a container port race and the command ran a second time (the second AI stack build took 62 s, from SAM's cache) | 201 s |
| Build time, billed | 4 min 30 s to 5 min 0 s, billed as 5 min: $0.40 |
| CloudFormation create of the full default stack set, waited for from the client | 42.4 min, `CREATE_COMPLETE` |
| Wall-clock at the client, upload to `CREATE_COMPLETE` | 47.9 min |
| CPU time the client used on this host | 7.5 s |
| Stack deletion afterwards (`aws cloudformation delete-stack`, from the client) | about 19 min, `DELETE_COMPLETE` |

What happened to each build, because three of the four did not end in a stack:

- The first create rolled back for a reason that has nothing to do with the
  runner: with the 19-character stack name `LMA-Stg-RemoteProbe`, the AI stack's
  `VirtualParticipantManager` function name is 66 characters, over Lambda's limit
  of 64. That was a limit of `develop` at 45b9a3a43; since #1637 the AI stack names
  its resources from the root stack's name, and stack names up to LMA's own limit
  of 25 characters deploy. The client reported
  `ROLLBACK_COMPLETE` after 31.8 minutes and exited 1, as it should.
- The second build failed in `sam build` with Docker's "port is already
  allocated": SAM CLI picks each build container's host port by test-binding a
  random free port and releasing it, so two of the parallel build containers can
  race for one. The build script now runs the command once more when that
  happens in a deploy run; it happened again on the fourth build, and the retry
  recovered it. Two of the four XLARGE builds hit it.
- The third build succeeded, and the stack rolled back after 16.2 minutes when
  the ASR MicroVM image did not stabilize. The ASR code was identical to the
  first build's, whose ASR stack was created, and the image build's own log
  group is removed by the rollback, so the cause is not known; the image build
  downloads its model bundle from an external host.
- The fourth build (with the retry) created `LMA-Stg-RProbe2`, the figures in the
  table above.

Waiting for CloudFormation inside the build (`--remote-wait`) would have added
the 42.4 minutes to the billed time: 48 minutes on `XLARGE` is $3.83, against
$0.40 when the client waits.

### Deploy mode: a `staging` head whose publish builds the container images

On 2026-12-24, `staging` at afff84255 (whose publish builds the transcriber and
Virtual Participant images with `docker buildx`) was deployed as the throwaway
stack `LMA-Stg-RPStg` with `python3 scripts/remote_run.py deploy --repo
<staging worktree> --stack-name LMA-Stg-RPStg --prefix lma-stg-rpstg
--admin-email <email>`, then deleted.

| | Value |
|---|---|
| Compute type | `BUILD_GENERAL1_XLARGE` |
| The command up to the create call (the Virtual Participant image build 447 s) | 657 s |
| Build time, billed | 12.8 min, billed as 13 min: $1.04 |
| CloudFormation create, waited for from the client | 36.3 min, `CREATE_COMPLETE` |
| Wall-clock at the client | 49.3 min |

### Cost summary

| Run | Compute type | Billed minutes | Cost |
|---|---|---|---|
| UI test suite (`test-ui-force`) | `LARGE` | 4 | $0.08 |
| CI tooling tests (`test-ci-tooling`) | `LARGE` | 2 | $0.04 |
| Both container images (`docker-build-check-all`) | `LARGE` | 10 | $0.20 |
| A from-code deploy of `develop`, client waits for the stack | `XLARGE` | 5 | $0.40 |
| A from-code deploy of `staging` (builds the container images) | `XLARGE` | 13 | $1.04 |
| The same with `--remote-wait` (estimate from the measured times) | `XLARGE` | 48 | $3.83 |

The stack itself costs what any LMA stack costs; the runner adds nothing to it.
S3, CloudWatch Logs and API charges per run are fractions of a cent, and the
stack costs nothing while no build runs.

## What it does not do

- It does not retry a deploy whose stack rolled back only because a MicroVM image
  did not stabilize. `lma deploy --wait` does that (up to twice), but by default
  the remote `lma deploy` runs without `--wait` and the client waits for the stack
  itself, so such a rollback ends the run with exit 1; deploy again. To keep the
  CLI's retry, pass `--remote-wait`, which waits inside the build and is billed for
  the whole stack operation (about $3.83 instead of $0.40 for a new stack on
  `XLARGE`).
- It runs the working tree, not the merge result of a pull request with its base,
  which is what CI runs. Merge the base in first when the branch is behind.
- A gate run's verdict is not CI's. It is another instance of each check, closer
  to CI than a shared host is, and GitHub CI still runs on the pull request.
- It holds no cache between runs, so every run pays its setup again (about a
  minute and a half; see `phases.tsv`), and `lma deploy --from-code` always
  rebuilds every stack, because the local `.checksum` files that let a repeated
  local build skip unchanged stacks are not uploaded.
- It does not run the integration tests themselves. They are network-bound, not
  CPU-bound, and need test-user credentials that should not be passed through the
  staging bucket; run `make integ-tests` from your machine against the stack the
  remote deploy built.
