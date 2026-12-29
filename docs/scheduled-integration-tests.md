---
title: "Scheduled Integration Tests"
deployment: [cloud]
---

<!--
Copyright (c) 2025 Amazon.com
This file is licensed under the MIT-0 License.
See the LICENSE file in the project root for full license information.
-->

# Scheduled Integration Tests

The suite in `integ-tests/` runs against a **live deployed LMA stack**. It is the
only thing in this repository that exercises the WebSocket transcriber, Amazon
Transcribe, Kinesis, the Call Event Processor and the LMA API together in one pass —
and it has historically run only when someone remembered to run it.

The `nightly_integ_tests` job in `.gitlab-ci.yml` runs it on a schedule instead.
This page is the one-time setup that job depends on. Until it is done the job
does not run at all, and if it is half-done the job fails rather than passing
quietly.

It is GitLab-only. The GitHub repository is public and the stack lives in an
internal AWS account, whose id cannot be committed here; the GitLab mirror's
runners and masked variables are where that belongs.

## What the nightly run does

Three stages, in order, every night:

| Job | Does | Posts to Slack |
|---|---|---|
| `nightly_publish` | Builds the scheduled commit and uploads its artifacts | only if it fails |
| `nightly_deploy` | Deploys those artifacts to `lma-integtest1` | only if it fails |
| `nightly_integ_tests 1/3` to `3/3` | `make integ-tests-nightly SHARD=K/3` against that stack, one after the other: each runs a third of the suite's files | never |
| `nightly_integ_report` | Reads every shard's report and status; fails if any shard did not pass or left no report | always |

So the stack is rebuilt from the scheduled ref before the suite runs, and a
green nightly means **this branch** works — not that some older build still
does. Exactly one Slack message arrives per run, from whichever stage decided
the outcome.

### Why three stages and not one job

Two reasons, and the second one is a hard constraint rather than a preference.

**The run has to fit inside its AWS credentials.** The runner's credential
vendor is a one-shot `pre_clone` step: it assumes the role once, writes the
default profile, and never refreshes. The session is role-chained, so STS caps
it at **one hour** whatever the role's `MaxSessionDuration` says. One job doing
all three stages would run past that and die on an expired token wherever the
next AWS call happened to fall — a failure that points at the call rather than
at the cause. Each job re-enters the pipeline and gets its own fresh hour, and
each carries a `timeout` **below** that hour, so credentials cannot expire
mid-job. Anything added to these jobs has to preserve that. Don't merge them.

The suite itself outgrew that hour (about 54 minutes by late November 2026,
and about 66 with the opt-in cases the nightly turns on), so it runs as three
shard jobs, each with its own hour. `integ-tests/shard.py`
assigns whole test files to shards, longest first onto the lighter shard, by
the seconds per file recorded in `integ-tests/shard_weights.json`; a file not
listed there counts as the median file. Refresh the weights from a night's
reports when the shards drift apart:

```bash
python3 integ-tests/shard.py --update-weights integ-tests-report-1.xml integ-tests-report-2.xml integ-tests-report-3.xml
```

When a shard nears its timeout, add a shard: raise `parallel:` on
`nightly_integ_tests` and `NIGHTLY_TEST_SHARDS` and the file lists on
`nightly_integ_report` together (a plumbing test checks they agree).

**A night on an old commit says so.** The schedule runs this GitLab project's
`develop`, which is brought up to date by push. `nightly_integ_report` runs
`integ-tests/upstream_note.py`, which compares the tested commit with the
public repository's `develop`; when that holds commits the tested one lacks and
the oldest is more than a day old, the post carries a line naming the tested
commit, how many commits it is behind and since when. Push `develop` to GitLab
when you see it.

**An overrun is still reported.** (This needs GitLab Runner 16.4 or later, which
reads `RUNNER_SCRIPT_TIMEOUT`; an older runner ignores it without a word. The
nightly's runners report 18.8 at the top of each job log.) A GitLab job that reaches its `timeout` is
killed outright and its `after_script`, which is where the Slack post is, never
runs. So each job also sets `RUNNER_SCRIPT_TIMEOUT` at least five minutes below
its `timeout`: the script is stopped first and the `after_script` still runs.
A shard stopped this way records a failed status and, usually, no JUnit
report; `nightly_integ_report` fails and its post names the missing report.

**A build failure and a test failure are different news.** Keeping them in
separate jobs is what lets the notification say which stage failed and what it
means for the stack — a failed publish leaves the stack untouched, while a
failed deploy can leave it rolled back, or with a rollback that could not
finish. A stack in that second state (`UPDATE_ROLLBACK_FAILED`) refuses every
update, so `nightly_deploy` first resumes such a rollback, once and skipping no
resource, before deploying (`integ-tests/resume_rollback.py`); if the resumed
rollback fails as well, the deploy job fails there and its output names
each resource that failed again and the reason it gave. If it is still running
after 15 minutes the job fails too, saying so, and the next night's deploy finds
it finished or resumes it again. See `--stage`
in `integ-tests/junit_summary.py`.

### The suite itself

`make integ-tests-nightly` is `make integ-tests` plus two things that matter
when nobody is watching the run:

| | `make integ-tests` | `make integ-tests-nightly` |
|---|---|---|
| Real-meeting tests (`-m "not live"`) | excluded | excluded |
| A skipped test | skips | **fails the run** (`--no-skips`) |
| Report | terminal output | JUnit XML, attached to the pipeline |
| Cognito test user | `LMA_TEST_USERNAME` / `LMA_TEST_PASSWORD` | Secrets Manager |

The `--no-skips` behaviour is the important one. The strongest test in the suite,
`test_ws_stream_transcribes_to_meeting`, skips itself when its credentials or its
optional dependencies are missing — correct for a local run, and wrong for a
scheduled one, where it would mean a green pipeline that streamed no audio and
checked no transcript. Under `--no-skips` a skip is a failure, so a lapsed secret
or a dropped requirement reports red. Tests excluded by a marker (`live`) are
still allowed to skip; see `integ-tests/conftest.py`.

The job also sets `LMA_TEST_LARGE_EXPORT` = `1`, so the meeting-export case that
writes more than 6 MB of transcript (`integ-tests/test_meeting_export.py`), which
a local run skips unless asked for, runs every night.

The job also sets `LMA_INTEG_EVENTS_CONTROL` = `1`. With it, the meeting events
test (`integ-tests/test_meeting_events.py`) keeps a standing EventBridge rule,
`lma-integ-events-control`, on the stack's meeting event bus. The rule sends
every LMA event for a probe meeting (a `meetingId` starting
`integ-test-events-`) to the SQS queue `<bus name>-integ-control`, whose
messages expire after an hour. Each run makes and deletes its own rule, and
waits until that rule is a minute old and has delivered its last three test
events in a row before it starts the meeting. A rule that new can still miss an event while it reaches
all of EventBridge's hosts, so the events the control rule received for the
meeting count as received too. When an event is missing from both, the failure
says so, and says whether the control rule is old enough for that to mean the
event was not published for that meeting. A local run leaves the control rule
out unless you set the variable.

The stack's own help for `EnableMeetingEvents` asks you to remove rules you
added to the bus before switching meeting events off, and the control rule
counts. Remove it, and its target and queue, before you switch meeting events
off or delete the stack:

```bash
AWS_PROFILE=<profile> python integ-tests/meeting_events_probe.py <stack-name> --remove-control
```

### The publish in CodeBuild

These shared runners cannot run Docker. They are unprivileged Docker executors:
a docker-in-docker `services:` container never passes its health check, and a
`dockerd` started inside the job fails because it may not mount an overlay
filesystem or change iptables (measured on the untagged and the
`arch:amd64`/`size:large` runners, December 2026). The IDP repository's answer,
a docker-in-docker service on its privileged `sandbox:amd64` runners, is not
available here: no runner on this instance has that tag. Every build the publish
runs is a `docker buildx` build (the transcriber and Virtual Participant images,
the AI stack's Lambda images and zips, and the meeting assistant setup stack's
zips and layers), so **`nightly_publish` runs the whole publish in AWS
CodeBuild**, as IDP's `integration_tests` job hands its publish and deploy to a
privileged CodeBuild project in its CI account.

The job packages the commit, uploads it to the remote runner's staging bucket,
starts a build on the privileged project `lma-remote-runner-deploy` and streams
its log (`scripts/ci/gitlab_remote_run.sh`, which runs `scripts/remote_run.py`;
the projects are [the remote runner](remote-runner.md),
`scripts/ci/cfn/remote-runner.yml`). The build checks the commit out from the
public repository, starts its own Docker daemon and runs `lma publish --force`
with `LMA_IMAGE_BUILDER=local`, so every image is built there, on the build's
service role's credentials. The job exits with the publish's exit status; when
the job is stopped, including by its script timeout, the client stops the build.
The build's own limit (`LMA_NIGHTLY_PUBLISH_BUILD_MINUTES`, 40) ends before the
job's 49-minute script limit, so an overrun is reported as a timed-out build. The
build reads the commit from GitHub, so the commit being tested must be there:
`develop`, `staging` and the other branches of the public repository are, while
a commit that exists only on GitLab, or only on a fork, fails at checkout with a
message saying so.

The runner stack is created by the first night in an account that does not have
it (`remote_run.py configure --create-if-missing`); a stack that already exists
is used as it is and never updated by a run, so update it by hand after changing
its template (the command is in the template's header). The role in
`AWS_CREDS_TARGET_ROLE` therefore needs, besides what the deploy needs, the
permission to create that stack once (a role with `AdministratorAccess` in a
dedicated test account, as recommended under
[3. An IAM role the pipeline can assume](#3-an-iam-role-the-pipeline-can-assume),
has it) and afterwards `cloudformation:DescribeStacks` on it, `s3:PutObject` and
`s3:GetObject` in its staging bucket and `s3:ListBucket` on it (the client lists
the run's results under `runs/`), `codebuild:StartBuild`, `BatchGetBuilds`
and `StopBuild` on `lma-remote-runner-deploy`, and `logs:GetLogEvents` on its
log group. The deploy and the test shards are unchanged: CloudFormation does the
deploy's work and the suite needs no Docker, so both run on the runner.

The IDP project's `images_smoke` job, which builds every image on merge
requests, has its LMA counterpart in the GitHub workflow rather than here,
because GitHub's hosted runners have Docker: the `Publish-time image builds`
job runs `make images-smoke` (`scripts/ci/images_smoke.py`) on pull requests
that change an image's sources, building every image the publish builds with
`--no-cache` and uploading nothing.

**Measured (December 2026)**, on three nightly runs from a branch against a
throwaway stack in a development account: the `nightly_publish` job took 14.1,
14.7 and 14.5 minutes of its 49-minute script limit, of which the CodeBuild build
(`BUILD_GENERAL1_XLARGE`) was 12.5, 12.9 and 12.8 minutes: about 2.5 minutes to set
up its tools, 7.5 for the Virtual Participant image, under 2 for the AI stack's
61 Lambda builds and the web UI, and under a minute each for the transcriber image
and the meeting assistant setup stack. The rest of the job is its own setup and
the upload of the commit (about 72 MB). The 40-minute build limit is about three
times the build's measured time. `nightly_deploy`, updating the stack, took 19.8,
16.1 and 17.4 minutes of its 49-minute limit, and the three test shards 13.0, 30.2
and about 32 minutes of their 44-minute script limits. When the job is stopped, the client stops the build; that the
runner delivers the stop signal through the job's `| tee` pipeline has not been
observed yet, so after cancelling a run, check that its build in the
`lma-remote-runner-deploy` project stopped too.

## How a failure reaches you

Four independent paths, so a red nightly cannot go unnoticed:

1. **Slack.** Each job's `after_script` can post to a channel, and exactly one
   of them does per run: `nightly_publish` and `nightly_deploy` post only when
   they fail, the test shards never post, and `nightly_integ_report` posts pass
   or fail for all shards together. The message is short: on a pass, the
   branch, commit, tests passed and the night's duration, then one line of what
   ran and how many tests were skipped (opt-in, and unexpected), and a third line
   only when the night tested a commit behind the public `develop`; on a failure,
   where it failed (the stage, or which test shards), the failed and passed
   counts, up to three failed tests with a phrase each, one line of cause, and
   the same line of what ran (a stale-commit note takes one failed test's
   line). For a failed publish the cause is the last decisive line of the job's
   output, or the line saying a resumed rollback failed again and needs a
   person; for a failed deploy it is the first resource that failed on its own
   account, read from the stack's events through every nested stack, with the
   first line `failure_cause.py` quotes under it for a failed in-stack CodeBuild
   image build (the failed build phase, or the build log), and the line of what
   ran names the state the deploy left the stack in (`integ-tests/failure_cause.py`, whose full output is the job's
   `failure-cause.txt` artifact). When the tests failed, the cause is the
   triage agent's root cause, when it determined one. The one link is the
   pipeline on a pass, its test report when tests failed, and the failed job
   when an earlier stage failed. Needs the `SLACK_WEBHOOK_URL` variable from
   [step 4](#4-cicd-variables); absent, the job logs one line and skips the
   post. Setup and examples are in [step 6](#6-optional-the-slack-notification).

   LMA's own failures are listed first. A test that `--no-skips` failed because
   the run lacks something it needs (a variable, a secret, a dependency), or
   whose fixture found its setup missing, is tagged **[run setup]**, and its
   skip is counted as unexpected. A failure the Google Meet test marks as the
   Virtual Participant not getting into the third-party meeting, which it does
   only when every VP it launched ended (`ENDED` or `COMPLETED`) without
   joining, is tagged **[meeting platform]**. A `FAILED` VP, one that never
   became active, and any other failure of a test that joins a real meeting are
   LMA's. A night whose only failures are those two kinds says so in its
   headline. The kinds come from the `lma_failure_kind` JUnit property
   (`integ-tests/failure_kind.py`). The JUnit report in the job artifacts names
   every check that ran.
2. **Email.** GitLab's **scheduled-pipeline failure notification** goes to the
   owner of the schedule. This is on by default for scheduled pipelines; confirm
   the schedule's owner is a person who reads that mailbox, because the schedule
   is owned by whoever created it. For a distribution list instead of one
   person, add the *Pipeline status emails* integration under **Settings >
   Integrations**, with "Notify only broken pipelines" on. ⚠️ That integration
   cannot filter by pipeline **source**, so it will also mail every failed
   `develop` push pipeline, not just the nightly.
3. **The JUnit report** is attached to the pipeline, so the failing test and its
   assertion message are visible on the pipeline page without opening a log.
4. **`--no-skips`**, as above: the failure modes that would otherwise be silent
   become ordinary test failures.

⚠️ **None of these is a heartbeat.** All four are event-driven, so a schedule
that silently stops firing produces exactly the same quiet as a month of passing
runs. **Build > Pipeline schedules** shows the last run and its status per
schedule, and is the only view that answers "did it run at all".

### Triage of a failed run

A test's assertion often names a symptom rather than a cause.
`test_ws_stream_transcribes_to_meeting` reports "no transcript segments were
produced within 90s" whether the WebSocket server rejected the upgrade,
Transcribe refused the stream, the Kinesis consumer errored, the Call Event
Processor threw, or the Cognito test user's password has lapsed — and the
evidence that tells those apart is in several CloudWatch log groups, not in the
pytest output.

So when the suite fails, `integ-tests/failure_agent.py` runs Claude Code
headless against Bedrock, hands it the JUnit report and the run's full output
**on disk**, and lets it grep those, read the repository, and query the live
stack. Its `ROOT CAUSE:` line, when it determined one, is the Slack
message's cause line, and the whole report is kept as the shard's
`triage-report-<K>.txt` artifact. On disk rather than in
the prompt because a nightly's output is tens of thousands of lines, most of
them pytest progress: a file it greps costs almost nothing, where the same text
as prompt tokens would not.

Enable it with **`LMA_FAILURE_AGENT=1`**. It is off by default so that a slow
or flaky agent cannot destabilise the nightly.

⚠️ **It needs its own read-only role**, named in
`LMA_FAILURE_AGENT_ROLE_ARN`, and **refuses to run without one** rather than
falling back to the job's own credentials — which are administrative in the
test account, so an agent inheriting them could delete the stack it was asked
to diagnose. The trust policy needs `sts:TagSession` as well as
`sts:AssumeRole`: the credential vendor's session carries transitive tags, so a
chained assume that cannot pass them on is denied. Three further points, in
decreasing order of how much they protect you:

- **IAM is the boundary.** `ReadOnlyAccess` plus `bedrock:InvokeModel` on the
  Claude models is all the role needs.
- **The harness allowlist is a speed bump, not a boundary.** `--allowedTools`
  lists read-only verbs, but Bash allowlist rules are prefix globs, so
  `Bash(aws logs *)` does not stop a chained
  `aws logs … ; aws cloudformation delete-stack …`. Treat it as noise reduction.
  With nobody to approve a prompt, the forms it does refuse are refused
  outright: command substitution (`$(…)`, backticks) and a leading
  `VAR=value`. So the brief gives the agent the run's window in epoch
  milliseconds rather than leaving it to compute one, and the job log lists
  each command the agent was denied (`failure-agent: denied: …`).
- **The agent never decides pass/fail.** Python owns the verdict; the agent is
  advisory, and returns nothing rather than guessing. A notification that
  called a run green because an agent said so would be worse than no agent.

It is capped three ways — turns, dollars, and a wall clock — all inside the
job's timeout and so inside the one-hour credential ceiling. Observed: about
1–3 minutes and $0.20–$0.50 per failure.

### Why the notification is posted by the job

GitLab's own Slack integration, and its pipeline **badge**, both key off
`pipeline_events` for a branch and cannot filter by pipeline **source**. Either
one would therefore report every push pipeline on `develop` as well, which is
the majority of them and is not what anybody subscribed for. The job's
`after_script` is the only place that knows the run was the scheduled one, and
the only place that has the JUnit report to summarise.

## One-time setup

### 1. A long-lived target stack

The convention is `lma-integtest1`, in **`us-west-2`** — note that this is not
the region a default profile resolves to, and a wrong region here reports the
stack as non-existent rather than as misconfigured.

It lives in an account of its own, used for nothing else, so that a run that
leaves something behind cannot disturb anybody's work and the test user below
is the only human-shaped identity in it. Deploy it from the published template
once, which needs no local build:

```bash
lma deploy --stack-name lma-integtest1 --region us-west-2 \
    --admin-email you@example.com --wait
```

Thereafter refresh the deployed code when you want to — deliberately, and **not**
what the nightly does:

```bash
AWS_PROFILE=<the test account> make integ-deploy-and-test STACK=lma-integtest1
```

**VPC Block Public Access needs no setup of its own.** A newly created account
may have VPC Block Public Access (BPA) set to `block-ingress`, which drops
inbound internet-gateway traffic for the whole account without changing
security groups or NACLs. The stack excludes its own two public subnets from it
(`CreateVpcBlockPublicAccessExclusions`, default `true`; see
[VPC Block Public Access](infrastructure-and-security.md#vpc-block-public-access)),
so leave the account-wide setting as it is and do not create exclusions by hand.
`integ-tests/test_vpc_block_public_access.py` checks that the two public
subnets are excluded and that nothing else in the stack's VPC is, the VPC
itself included, so an exclusion created by hand for the VPC fails that test.

An account set up from an earlier version of this page has such an exclusion
for the stack's VPC. Find it and delete it; the stack's subnet exclusions keep
capture working without it. The first two commands look up the VPC id, from
the `VPC` resource of the stack's nested VPC stack:

```bash
VPC_STACK=$(aws cloudformation describe-stack-resource --region us-west-2 \
    --stack-name lma-integtest1 --logical-resource-id VPCSTACK \
    --query StackResourceDetail.PhysicalResourceId --output text)
VPC_ID=$(aws cloudformation describe-stack-resource --region us-west-2 \
    --stack-name "$VPC_STACK" --logical-resource-id VPC \
    --query StackResourceDetail.PhysicalResourceId --output text)
aws ec2 describe-vpc-block-public-access-exclusions --region us-west-2 \
    --query "VpcBlockPublicAccessExclusions[?ends_with(ResourceArn, '/$VPC_ID')].[ExclusionId,State,ResourceArn]" \
    --output table
aws ec2 delete-vpc-block-public-access-exclusion --region us-west-2 \
    --exclusion-id <exclusion-id>
```

Use the exclusion id the third command lists. An exclusion goes from
`delete-in-progress` to `delete-complete` within a few minutes; the test counts
only exclusions that are `create-complete` or `update-complete`.

### 2. A Cognito test user, in Secrets Manager

Create a user in the stack's user pool for the audio streaming test, then store
its credentials as a JSON secret. The tests read the secret directly, so the
password never becomes a CI variable or reaches a job log.

```bash
aws secretsmanager create-secret \
    --region us-west-2 \
    --name lma/integ-tests/cognito-user \
    --description "Cognito user for the scheduled LMA integration tests" \
    --secret-string '{"username":"integ-tests@example.com","password":"REPLACE_ME"}'
```

The accepted keys are `username` (or `email`) and `password`. A secret that is
missing a key, or is not JSON, fails the run with a message naming the problem —
it does not fall back to skipping. See `integ-tests/cognito_test_user.py`.

### 3. An IAM role the pipeline can assume

The job gets short-lived, job-scoped credentials from the GitLab instance's
**AWS Credential Vendor**: name a role in `AWS_CREDS_TARGET_ROLE` and the runner
assumes it and writes the result to the default profile in the credential search
order. No long-lived access key is stored anywhere, and the job's own
`before_script` does nothing but check the variable is set and print the
resulting identity. See
[Vending AWS credentials to CI/CD jobs](https://docs.hub.amazon.dev/docs/gitlab/user-guide/howto/vending-aws-credentials/).

**The role deploys the stack, so it needs the permissions to do that.** The
nightly publishes artifacts to S3 and then updates a stack of a dozen nested
stacks that create IAM roles, Lambda functions, ECS services, CloudFront
distributions, Cognito pools, Kinesis streams and DynamoDB tables. Enumerating
that as a least-privilege policy is not practical to keep correct: every miss
surfaces as a nightly that fails partway through a deploy, which is precisely
the unreliable signal this schedule exists to replace.

So the containment here is **the account, not the role**. Give the test account
nothing but this stack, let nobody else deploy into it, and grant the role
broad permissions **within it** — `AdministratorAccess` is a reasonable choice
for a dedicated test account and a bad one anywhere else. The trust policy
below is then what limits who can use it: one GitLab group and one project.

If you would rather scope the role down, the suite itself — as opposed to the
deploy — needs only read access to the stack and its resources (CloudFormation,
ELBv2, ECS, Kinesis), `execute-api:Invoke` on the stack's REST API (`/prod/POST/iam/op/*`), read/write on the
EventSourcing DynamoDB table (it creates rows and deletes them),
`dynamodb:DescribeContinuousBackups` on the stack's DynamoDB tables (to compare
their point-in-time recovery with the stack parameter),
`states:StartSyncExecution` on the Virtual Participant scheduler, use of the
stack's KMS key through those services, and `secretsmanager:GetSecretValue` on
the secret above (and on the live meeting secret, if that test is on). The Cognito side needs no IAM at all: the test user
authenticates over the public SRP API with the password from the secret.

The trust policy is a template with two values to fill in — your GitLab group
and project, as they appear in the project URL. Do **not** change the principal:
`arn:aws:iam::979517299116:role/gitlab-runners-prod` is the runner role the
credential vendor jumps through, and it is the same for every project.

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {
      "AWS": "arn:aws:iam::979517299116:role/gitlab-runners-prod"
    },
    "Action": ["sts:AssumeRole", "sts:TagSession"],
    "Condition": {
      "StringEquals": {
        "aws:PrincipalTag/GitLab:Group": "your-group",
        "aws:PrincipalTag/GitLab:Project": "YOUR-PROJECT"
      }
    }
  }]
}
```

`sts:TagSession` is required, not optional — the vendor tags the session with
the group and project, which is what these conditions read. Always condition on
**both**: a project-only condition would let a same-named project in another
group assume the role. The values are case-sensitive and must match the project
URL's path segments.

> **Why not OIDC.** An `id_tokens:` block and an IAM OIDC provider are the
> obvious shape for this and do not work on `gitlab.aws.dev`: its OpenID
> discovery and JWKS endpoints sit behind the same authenticating edge as the
> rest of the instance, so IAM cannot fetch the keys to validate a job's token.
> The credential vendor is the supported path on this instance.

### 4. CI/CD variables

Under **Settings > CI/CD > Variables**, or on the schedule itself:

| Variable | Required | Notes |
|---|---|---|
| `AWS_CREDS_TARGET_ROLE` | yes | The role from step 3. **Mask it** — it contains the account id, which must not appear in this public repository. Read by the runner's credential vendor, not by anything in this repository, so the name is fixed. |
| `LMA_TEST_USER_SECRET_ID` | yes | The secret from step 2, e.g. `lma/integ-tests/cognito-user`. |
| `NIGHTLY_INTEG` | yes | `true`. Set on the *schedule*, so only that schedule runs the job. |
| `LMA_INTEG_STACK` | no | Defaults to `lma-integtest1`. |
| `AWS_DEFAULT_REGION` | no | Defaults to `us-west-2`. |
| `SLACK_WEBHOOK_URL` | no | The webhook from step 6. **Mask it, and do not protect it** — see step 6. Absent, the Slack post is skipped. |
| `LMA_FAILURE_AGENT` | no | `1` enables the failure-triage agent. Off by default. |
| `LMA_FAILURE_AGENT_ROLE_ARN` | if the agent is on | The **read-only** role it runs as. **Mask it.** Without it the agent declines to run; see [Triage of a failed run](#triage-of-a-failed-run). |
| `LMA_TEST_MEET_URL` | no | A Google Meet link for the [Google Meet end-to-end test](#optional-a-google-meet-meeting). **Mask it.** Absent, that test skips. |
| `LMA_TEST_VP_LIVE_MEETING` | no | `1` runs the [live meeting test](#optional-a-virtual-participant-in-a-live-meeting), which reads its meeting from Secrets Manager. Absent, that test skips; set, a missing secret fails the run. |
| `LMA_TEST_LIVE_MEETING_SECRET_ID` | no | The secret that test reads. Defaults to `lma/integ-tests/live-meeting`. A secret name, not its value, so it need not be masked. |

### Optional: a Google Meet meeting

`integ-tests/test_meet_end_to_end.py` starts a scripted guest in a real Google
Meet meeting (`scripts/meeting_guest`), sends a Virtual Participant to the same
meeting, and has the guest play a two-voice conversation and send a chat
message. It passes when the speech and the chat message are in the
meeting's transcript, and takes about ten minutes.

It needs a meeting that admits anonymous guests with nobody hosting it:

1. In Google Calendar, create an event that recurs daily with no end date, and
   add Google Meet video conferencing to it. A recurring event's link does not
   expire.
2. In the meeting's **Host controls**, set **Meeting access** to **Open**, so
   anyone with the link joins without being admitted.
3. Set the link as the `LMA_TEST_MEET_URL` variable (masked) in step 4.

The guest runs as a one-off ECS task from the stack's own Virtual Participant
image, with no task role; its audio, commands and screenshot move through
presigned URLs under `meeting-guest/` in the recordings bucket, which are
deleted when it leaves. Google Meet sometimes turns an anonymous guest away
whatever it does, or leaves it waiting. The guest retries, then a fresh guest
task is tried, and when Meet has not let one in after three tasks or ten
minutes in all, the test skips rather than failing the run (it carries the
`external_meeting` marker, which `--no-skips` leaves alone). A Virtual
Participant that cannot join is a failure.

### Optional: a Virtual Participant in a live meeting

`integ-tests/test_vp_live_meeting.py` sends a Virtual Participant into a real
meeting that nobody else attends, with no scripted guest. It uses
`client.vp.create`, which is the path `lma vp create` takes and the one the Web
UI's Create form follows: the `createVirtualParticipant` mutation, then the
Virtual Participant scheduler state machine. It runs two tests, each with its own
Virtual Participant, and takes about five minutes in all.

Both tests first wait for the Virtual Participant to be admitted (`JOINED`, up to
seven minutes, with one relaunch when the platform refuses it at the join step)
and then for it to start transcribing (`ACTIVE`, with a `CallId`). They then check
that the meeting record `c#<CallId>` has been written to the EventSourcing table.

| Test | Then | Passes when |
|---|---|---|
| `test_vp_leaves_a_meeting_it_is_alone_in` | Leaves the Virtual Participant alone in the meeting. | It leaves by itself once its five-minute wait for a first attendee is over (the test allows eight minutes), as `COMPLETED` with the end trigger `attendees-left`, or `participants-watchdog` when Zoom's participants-pane poll sees it first, and the meeting record reaches `ENDED`. |
| `test_vp_ended_from_lma_leaves_the_meeting` | Ends it the way the End button does (`endVirtualParticipant`), as soon as it is transcribing. | The row carries the test's end reason and a clean terminal status, and the meeting record reaches `ENDED`. |

For the second test, the expected status depends on the stack's `VPLaunchType`
parameter, which the test reads. The end mutation always writes `ENDED` first.
Under `FARGATE` or `EC2` it then stops the ECS task, whose shutdown handler writes
`COMPLETED` over that `ENDED`, so the test requires `COMPLETED`. Under the default
`MICROVM` it deletes the MicroVM instead. Nothing in the code shows whether the
handler gets to run before the MicroVM is gone, and that has not been observed,
so the test accepts `ENDED` or `COMPLETED` there, and does the same when it cannot
read the parameter. It prints the status it saw. It fails on `FAILED`, on a status
that is not terminal, and on a missing end reason.

The test cannot check two things without a second participant in the meeting.
Whatever the Virtual Participant posts in the meeting chat, including its
introduction and the consent notice where consent is on, is deliberately kept
out of its own transcript, and nobody else is there to read it. There is also no
speech to transcribe. The [Google Meet end-to-end test](#optional-a-google-meet-meeting)
above covers both, using the scripted guest. The two tests can share one meeting.

The Meeting Consent mode must not be opt-in on the test stack. Under opt-in, the
Virtual Participant waits for consent before it transcribes, nobody in an empty
meeting gives it, and the test fails at the `ACTIVE` step with a message that says
so.

**The meeting.** Use a meeting that admits participants with nobody hosting it
and nobody admitting them:

- **Google Meet** (the default, and the platform this was designed for). Follow
  the steps in the previous section: a calendar event that recurs daily with no
  end date, so its link does not expire, and **Host controls > Meeting access >
  Open**, so that anyone with the link joins without being admitted. If the
  meeting belongs to a Google Workspace organisation, its admin settings must
  also let people without a Google account join that organisation's meetings,
  because the Virtual Participant joins as an anonymous guest. The value must be
  the `meet.google.com/abc-defg-hij` link of the meeting itself; a meeting-nickname
  (`/lookup/`) link only opens for signed-in members of the organisation and is
  refused.
- **Zoom** works only with the stack's Meeting SDK credentials set (see
  [Zoom Meeting SDK Join](zoom-meeting-sdk.md)). Zoom blocks automated joins
  through its web client, which is the default method. Without Zoom's approval of
  the SDK app, it can join only meetings hosted on the app owner's own account. The
  meeting needs the waiting room off and **Allow participants to join before host**
  on, and a recurring meeting with no fixed time keeps the same ID. Put the
  passcode in the secret. A free Zoom account limits a meeting's length, so use a
  licensed host.
- **Microsoft Teams** needs a tenant that allows anonymous users to join meetings,
  and the meeting option **Who can bypass the lobby?** set to **Everyone** (see
  [Teams ACS SDK](teams-acs-sdk.md)). Teams' web client can challenge an anonymous
  join with a CAPTCHA, which an unattended run cannot answer. The ACS SDK join
  method avoids that, but it needs an Azure Communication Services resource and
  a tenant that lets ACS users join, which a tenant decides separately from
  browser guests; when it does not, the VP falls back to the web client.

The Zoom and Teams variants have not been run by this test. The secret format
accepts them, but only the Google Meet setup has been designed against.

**The secret.** Store the meeting in Secrets Manager, in the stack's account and
Region, either as a bare Google Meet link or as a JSON object:

```bash
aws secretsmanager create-secret \
    --region us-west-2 \
    --name lma/integ-tests/live-meeting \
    --description "Meeting the scheduled LMA integration tests send a Virtual Participant to" \
    --secret-string '{"url":"https://meet.google.com/abc-defg-hij"}'

# Another platform: platform, meeting_id (or url), and password if it has one.
#   '{"platform":"ZOOM","meeting_id":"1234567890","password":"REPLACE_ME"}'
```

`platform` defaults to `GOOGLE_MEET` and is one of `ZOOM`, `TEAMS`, `CHIME`,
`WEBEX` or `GOOGLE_MEET`. A secret that cannot be read, is not a JSON object,
names an unknown platform, has no meeting, or holds a Google Meet value that is
not a meeting code or link fails the run, with a message that names the secret
and the problem but never quotes the value. A meeting link lets anyone who has it
join the meeting, so it is kept out of CI variables and out of the test's output.
Failure messages pass any status text the Virtual Participant wrote through a
redaction step first.

**Turning it on.** Set `LMA_TEST_VP_LIVE_MEETING` = `1` on the schedule (step 4),
and `LMA_TEST_LIVE_MEETING_SECRET_ID` if the secret has another name. The job's
role needs `secretsmanager:GetSecretValue` on the secret, which a role with
`AdministratorAccess` in the test account already has.

Without the flag the test skips, and `--no-skips` allows that skip because the
module carries the `external_meeting` marker. With the flag set, nothing in the
module skips. A missing secret, a Virtual Participant that does not join, one
that does not start transcribing, and one that stays in an empty meeting are each
reported as a failure.

⚠️ **Mind the job's timeout.** The test adds about five minutes, and up to
roughly twenty when every wait runs to its limit. Each test shard is capped at 50
minutes so that it stays inside the one-hour credential ceiling. Check the
shards' recent durations before turning this on, and add a shard (see [Why
three stages and not one job](#why-three-stages-and-not-one-job)) rather than raising the
cap, which that ceiling rules out.

Run it by hand against the same stack:

```bash
AWS_PROFILE=<the test account> AWS_DEFAULT_REGION=us-west-2 LMA_TEST_VP_LIVE_MEETING=1 \
    .venv/bin/python -m pytest integ-tests/test_vp_live_meeting.py --stack-name lma-integtest1 -s
```

### 5. The schedule

**Build > Pipeline schedules > New schedule**:

- **Interval**: a nightly cron outside working hours, e.g. `0 7 * * *` (UTC).
- **Target branch**: `develop`.
- **Variables**: `NIGHTLY_INTEG` = `true`.

Each test shard is capped at 50 minutes against an expected ~25 (22 of tests),
holds a `resource_group` so two runs, or two shards, cannot race on the same
stack, and is `interruptible: false` so a cancellation cannot skip the cleanup the mutating
tests do in a `finally`.

### Optional: keep develop in step with GitHub

The schedule runs this GitLab project's `develop`. GitLab pull mirroring is not
available on this instance, so without this `develop` moves only when someone
pushes it. The `sync_develop` job fast-forwards it to the public GitHub
repository's `develop` (`scripts/ci/sync_develop.py`). It only ever
fast-forwards: when `develop` here has commits of its own it pushes nothing and
fails, naming them.

1. Protect `develop` (**Settings > Repository > Protected branches**), with
   Maintainers allowed to push and merge and force push off.
2. Create a project access token (**Settings > Access tokens**): role
   Maintainer, scope `write_repository` only, the longest expiry allowed.
3. Store it as the CI/CD variable `DEVELOP_SYNC_TOKEN`, **masked** and
   **protected**.
4. Add a second schedule on `develop` with the single variable
   `SYNC_DEVELOP` = `true`, hourly, and at least once shortly before the
   nightly (for example `45 * * * *` in the nightly's time zone).

When the token nears its expiry, create a new one and replace the variable's
value. A failed sync shows on that schedule's pipelines; a nightly that tests a
commit more than a day behind also says so in its Slack post.

### 6. Optional: the Slack notification

The job builds its message with `integ-tests/junit_summary.py` and posts it with
`curl`. Everything below is about the Slack side of that.

The target is a **Workflow Builder** webhook rather than an incoming webhook,
because installing a Slack *app* needs workspace-admin approval that creating a
workflow does not. In Slack: **Tools > Workflow Builder > New workflow**, start
it **From a webhook**, and declare four variables on the trigger, all of type
**Text**:

| Variable | Carries |
|---|---|
| `status` | the headline: pass or fail, where it failed, the branch and short commit, the counts |
| `commit` | the short commit SHA the run used (also in the headline) |
| `job_url` | the one link, as a bare URL: the pipeline on a pass, its test report when tests failed, the failed job when publish or deploy failed |
| `summary` | the lines under the headline |

Then add a **Send a message to a channel** step whose template is `{{status}}`,
`{{summary}}` and `{{job_url}}` on three lines, pick the channel, publish the
workflow, and copy the webhook URL into `SLACK_WEBHOOK_URL`. A workflow set up
before the post was shortened needs its template edited to those three lines:
`status` now carries the whole headline, commit included, so a template that
also shows `{{commit}}` shows it twice.

The message is short on purpose. A pass is two lines and the link (three when
the night tested a commit behind the public `develop`):

```text
✅ LMA nightly passed — develop 26b6b5e2 · 657 passed · 100 min
Ran: publish, deploy, tests (3 shards) · Skipped: 168 opt-in (0 unexpected)
```

A failure is at most six lines and the link: the headline, up to three lines
naming a failed test and why, one line of cause from `integ-tests/failure_cause.py`
or the triage agent when there is one, and what ran:

```text
❌ LMA nightly failed at tests (shards 2, 3) — develop 1134038e · 2 failed / 649 passed
• test_ws_stream_transcribes_to_meeting — connected and meeting created, but 0 transcript segments for… (engine: Amazon Transcribe)
• test_mcp_layer_leaves_out_the_meeting_assistant_s_pinned_pa… — unexpected skip: no MCP servers layer is attached [run setup]
Cause (triage agent, shard 2): The commit 1134038 added a new test test_mcp_layer_leaves_out_the_meeting_assistant_s_pinned_packages that skips when no MCP…
Ran: publish, deploy, tests (3 shards) · Skipped: 166 opt-in (1 unexpected)
```

"Opt-in" counts every skip the run allows (an opt-in case or an optional
feature the stack does not have); "unexpected" counts the skips `--no-skips`
turned into failures. A `[run setup]` or `[meeting platform]` tag marks a failure
that is not LMA's own. Assertions, tracebacks and the triage agent's full report
are in the job artifacts behind the link.

Four things about this are easy to get wrong and fail quietly:

- **The four names are a contract.** A Workflow Builder trigger takes a flat
  JSON object whose keys are the declared variables and **silently ignores
  anything it does not recognise**. Renaming a key on either side posts a
  message with a blank variable rather than an error. The keys are built in
  `integ-tests/junit_summary.py`, whose module docstring says the same thing from
  the other direction.
- **Do not type Slack's `<url|label>` link syntax, backticks or asterisks into
  the message template.** Those are API mrkdwn: they render only in a body sent
  by an app, and a message composed in Workflow Builder shows them literally.
  Put `{{job_url}}` on its own line and Slack auto-links it, and use the
  editor's own formatting buttons for bold and code.
- **The CI variable must be masked and _not_ protected.** A protected variable
  is absent from pipelines on unprotected branches, so unless `develop` is a
  protected branch here the job would log "SLACK_WEBHOOK_URL not set" on every
  run and look like it was working.
- **The URL is a bearer credential**: anyone holding it can post to the channel.
  It belongs in a masked CI variable and nowhere in this repository, which is
  public.

The post only happens on a scheduled run (`$CI_PIPELINE_SOURCE == "schedule"`),
so clicking the job by hand does not interrupt a channel — the person who
clicked it is watching the pipeline. A failed post never changes the job's
verdict: the message is a report of the test result, not part of it. The payload
is built and printed to the log on every run regardless, and attached to the
pipeline as `slack-payload.json`, so "what did Slack get told" is answerable
after the fact.

### 7. Optional: a pipeline badge

**Settings > General > Badges > Add badge**, with the link
`https://<gitlab-host>/<group>/<project>/-/pipelines?ref=develop` and the image
`https://<gitlab-host>/<group>/<project>/badges/develop/pipeline.svg`. It then
appears on the project overview page.

⚠️ **The badge is source-blind.** It shows the latest `develop` pipeline of any
kind, so an ordinary push pipeline's result overwrites the nightly's — a green
badge does not mean the last nightly passed. Narrowing it to this job
(`…/badges/develop/pipeline.svg?job=nightly_integ_tests`) helps but does not fix
it, because a push pipeline that does not contain the job at all reports as
unknown. Treat the badge as a convenience and the Slack post, the email and the
pipeline-schedules page as the real signals.

## Verifying the setup

Run the schedule once by hand from the pipeline-schedules page ("Play") — which
counts as a scheduled run, so the Slack post happens too — and check four things
on the resulting pipeline:

1. `nightly_integ_tests 1/3` to `3/3` and `nightly_integ_report` ran at all. If the pipeline is empty, `NIGHTLY_INTEG` is
   not set to `true` on the schedule.
2. The job's log shows the assumed-role ARN it is operating as, printed before any
   test runs. A failure here is credentials, not code.
3. The **Tests** tab lists the individual tests, including
   `test_ws_stream_transcribes_to_meeting` as **passed** rather than skipped. A
   skip is reported as a failure, so this cannot be missed — but check it is
   present, because it is the reason the schedule exists.
4. The end of the `nightly_integ_report` log prints the summary and then
   `💬 Nightly result posted to Slack`, and the message arrived in the channel with every variable filled
   in. A blank variable in the message means the names in the workflow and in
   `junit_summary.py` disagree; `ℹ️ SLACK_WEBHOOK_URL not set` on a run that
   should have posted usually means the variable is **protected**.

## Running the same thing locally

```bash
# Exactly what the nightly runs, against the same stack (add SHARD=1/3,
# SHARD=2/3 or SHARD=3/3 for one shard's third of it):
AWS_PROFILE=default AWS_DEFAULT_REGION=us-west-2 \
    LMA_TEST_USER_SECRET_ID=lma/integ-tests/cognito-user \
    make integ-tests-nightly STACK=lma-integtest1
```

To see the notification a report would produce, without posting it anywhere:

```bash
python3 integ-tests/junit_summary.py --report integ-tests-report.xml \
    --status success --branch develop --commit "$(git rev-parse HEAD)"
```

The machinery this depends on — credential resolution, the `--no-skips` hook and
the notification payload — has its own unit tests, which need no AWS and run in
the fast pipeline:

```bash
make test-integ-plumbing
```

## The local deployment nightly

The [local deployment](local-deployment.md) (LMA on one computer, in Docker) is tested
nightly in two places, neither of which needs a stack:

| Where | What | Amazon Bedrock | Trigger |
|---|---|---|---|
| GitHub, workflow **Local deployment** | `make local-compose-check`, `./lma-local up`, `make local-smoke`, `./lma-local vp-smoke --platform TEAMS`, `./lma-local vp-consent-check`, on Linux x86_64 and Linux arm64 | Off (`LMA_LOCAL_AWS=off`): no AI features | Pull requests, pushes to `staging_local_dep`, and nightly once a scheduled start is in place ([below](#the-github-nightly)) |
| GitHub, workflow **Local deployment**, job **Local deployment bundle** | A [release bundle](local-deployment-distribution.md): `make local-release` for linux/amd64, pushed to a registry on the runner's own `127.0.0.1`, then, in an empty directory with no repository, `./lma-local up`, `smoke` and `vp-smoke`, and `./lma-local update` to a second release with the password kept | Off | As the row above |
| GitLab, job `local_deployment_nightly` | The same steps as the first row, plus `make test-local-mode`, on Linux x86_64 in AWS CodeBuild (not the bundle) | On: the AWS check, the meeting assistant, the summary, the wake phrase, live guidance, whiteboards, the agenda, speaker naming, the MCP server, the Virtual Participant to Teams' join page and the consent record | A pipeline schedule on `staging_local_dep` |

### The GitLab job

`local_deployment_nightly` hands `scripts/ci/local_deployment_nightly.py` to the
remote runner's deploy project, as [the nightly publish](#the-publish-in-codebuild)
does: the GitLab runners cannot run Docker. The build installs Docker Compose (pinned,
with its SHA-256), builds the images in a docker-container BuildKit builder (the
remote runner's Docker Engine cannot run the images' Dockerfile frontend in its own
BuildKit), exports the build role's credentials to the local deployment's server, and
runs each step as one test case of a JUnit report. A step that fails leaves the steps
that need it as not run; `./lma-local reset` runs at the end whatever happened. The
job attaches the report to the pipeline and posts one Slack message from the schedule
(the same `SLACK_WEBHOOK_URL` and workflow as the nightly above), headed **LMA local
deployment nightly**.

Setup, after the [one-time setup](#one-time-setup) above (it uses the same
`AWS_CREDS_TARGET_ROLE` and the same remote runner stack):

1. **Amazon Bedrock in the CI account.** The remote runner's deploy role allows
   `bedrock:*`. The account must also have access to the two models the local
   deployment's AWS check calls, the shipped defaults of the summary model and the
   meeting assistant model ([Configuration Guide](configuration-guide.md)), in
   `us-east-1` (the job's `LMA_LOCAL_NIGHTLY_BEDROCK_REGION`). For Anthropic models,
   an account must have submitted Anthropic's use-case form once in the Amazon Bedrock
   console. If the account cannot use them, the job fails at its first step that
   needs AWS, `build, AWS check and start (./lma-local up)`, and the report quotes the
   AWS check's message, which names the model and the Region.
2. **The schedule.** **Build > Pipeline schedules > New schedule**: target branch
   `staging_local_dep`, a nightly cron (for example `30 21 * * *` in the nightly's
   time zone, after the integration nightly), and the single variable
   `LOCAL_DEP_NIGHTLY` = `true`. Or with the API:

   ```bash
   glab api -X POST "projects/:id/pipeline_schedules" \
     -f description="Local deployment nightly (staging_local_dep)" \
     -f ref=staging_local_dep -f cron="30 21 * * *" \
     -f cron_timezone="America/New_York" -f active=true
   glab api -X POST "projects/:id/pipeline_schedules/<id>/variables" \
     -f key=LOCAL_DEP_NIGHTLY -f value=true
   ```

To run it once by hand, on any branch that is also on the public repository: **Build
> Pipelines > Run pipeline** with `LOCAL_DEP_NIGHTLY` = `true`, or
`echo '{"ref":"<branch>","variables":[{"key":"LOCAL_DEP_NIGHTLY","value":"true"}]}' | glab api -X POST "projects/:id/pipeline" --input - -H "Content-Type: application/json"`,
or `glab api -X POST "projects/:id/pipeline_schedules/<id>/play"` for the schedule's
own branch. A run started by hand does not post to Slack.

The same run without GitLab, in the remote runner of a development account:

```bash
python3 scripts/remote_run.py deploy --env LMA_LOCAL_AWS_REGION=us-east-1 -- \
  python3 scripts/ci/local_deployment_nightly.py --buildkit-container \
  --report /lma-remote/results/local-deployment-report.xml \
  --logs /lma-remote/results/local-deployment-logs
```

or on any machine with Docker and AWS credentials, from the repository root:
`python3 scripts/ci/local_deployment_nightly.py --report local-deployment-report.xml`.
On a Mac, the project skill `.claude/skills/local-deployment-test/SKILL.md` runs these
steps and the manual tests with a Claude Code session.

### The GitHub nightly

GitHub starts a scheduled workflow only from the default branch's copy of it, and
`local-deployment.yml` is only on `staging_local_dep` until that branch is merged
into `develop`. Its `schedule:` trigger therefore starts nothing yet; the nightly run
is a `workflow_dispatch` of the workflow on `staging_local_dep`, which GitHub accepts
from the API for a workflow file on any branch. Something on the default branch has to
send it, and until something does there is no GitHub nightly, only the runs on pull
requests and pushes. A small workflow on `develop` that runs
`gh workflow run local-deployment.yml --ref staging_local_dep` on a schedule, with the
repository's own `GITHUB_TOKEN` and `actions: write`, would send it; one is proposed in
[pull request 1711](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/pull/1711).
Once `local-deployment.yml` is on `develop`, its own schedule runs it. To dispatch it
by hand:

```bash
gh workflow run local-deployment.yml --ref staging_local_dep
```

## See also

- [`integ-tests/README.md`](../integ-tests/README.md) — what each test covers
- [Developer Guide](developer-guide.md#continuous-integration) — the rest of CI
- [Security Scanning (SRT)](security-scanning.md) — the other GitLab-only job
