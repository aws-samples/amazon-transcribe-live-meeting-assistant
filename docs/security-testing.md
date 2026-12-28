---
title: "Security Testing"
deployment: [cloud]
---

<!--
Copyright (c) 2025 Amazon.com
This file is licensed under the MIT-0 License.
See the LICENSE file in the project root for full license information.
-->

# Security Testing

LMA has five kinds of security test. Two read the repository and need no AWS
account; two call a deployed stack; and one, run by hand once per release, has
AWS's managed penetration testing service test a disposable stack.

| Test | What it reads or calls | How to run it | When it runs |
|---|---|---|---|
| **SRT** (static analysis, dependencies, infrastructure as code) | the repository | `make srt-scan` | GitLab merge requests; see [Security Scanning (SRT)](security-scanning.md) |
| **Static role checks** | the role matrix, `schema.graphql`, the Cognito template, the docs | `make test-ai-stack`, `make test-integ-plumbing` | every pull request that touches them |
| **Live access tests** | a deployed stack, as throwaway users | `make stacktest-rbac STACK=<name>` | every night, in the [scheduled integration run](scheduled-integration-tests.md) |
| **ZAP DAST** (OWASP ZAP, dynamic scan) | a deployed stack's web UI, MCP endpoint, REST API and realtime WebSocket API | `make stacktest-zap STACK=<name>` | weekly, or by hand, in GitLab |
| **AWS Continuum penetration test** (AWS Security Agent) | a disposable stack it deploys: the web UI, the REST and realtime WebSocket APIs, the transcriber and the MCP endpoints, as an Admin, a User and a Participant | `make stacktest-continuum MAX_TASK_HOURS=20 FROM_CODE=1 CONFIRM=1` | by hand, once per release; it is billed |

`make security-results` runs them as a set and writes one summary; see
[Running everything](#running-everything). Each release's counts are published
in `security/test-results/<version>/`; see [Release snapshots](#release-snapshots).

The role matrix, `lma-ai-stack/source/api/role-matrix.json`, is the single
source of truth for who may call each GraphQL operation and use each other entry
point. [User-Based Access Control](user-based-access-control.md) describes the
roles and per-meeting rules the tests hold the stack to.

## Contents

- [Live access tests](#live-access-tests)
- [ZAP DAST](#zap-dast)
- [AWS Continuum penetration test](#aws-continuum-penetration-test)
- [Running everything](#running-everything)
- [Release snapshots](#release-snapshots)
- [Schedule](#schedule)
- [What these tests do not exercise](#what-these-tests-do-not-exercise)
- [Reporting a result](#reporting-a-result)

## Live access tests

```bash
make setup-cli-dev
.venv/bin/pip install -r integ-tests/requirements.txt
AWS_PROFILE=default make stacktest-rbac STACK=<stack name> REGION=<region>
```

This runs two modules of `integ-tests/` against the stack:
`test_role_access.py` and `test_security_access.py`. It takes about ten
minutes, five of which are the wait for a token to expire (overlapped with the
other tests). A skipped test fails the run (`--no-skips`), except a test of a
feature the stack does not have (the MCP server when `EnableMCP` is `false`, the
Virtual Participant viewer path under the MicroVM launch type).

### What is checked

| Suite (in the report) | Module | What must hold |
|---|---|---|
| API role matrix | `test_role_access.py` | Every query and mutation is refused at the field to each role the matrix does not list, and every query is answered to each role it lists. The same module also checks, as plain test assertions rather than report lines, that each token names one role (`cognito:groups`, `lma_role`) and that the transcriber, the identity pool and the MCP API key endpoint admit each role as the matrix says. |
| API authentication | `test_security_access.py` | Every query and mutation sent with no `Authorization` header is refused, on the REST API (`/op/<field>`) and on its IAM route (`/iam/op/<field>`). A User's ID token is refused when its claims were changed (a role group added, the expiry moved), its signature altered, its header set to `alg: none`, or its claims signed by another key, with this pool's issuer or another one's. A genuine ID token issued to another app client of the user pool is refused. A genuine ID token is answered while fresh and refused after it expires. |
| API backend-only operations | `test_security_access.py` | Every operation only backend roles may call (the matrix's `backendOnly`), and every query that also accepts backend roles (`alsoIam`), is refused to a request signed with SigV4 by the web UI's identity-pool credentials, for an Admin, a User and a Participant. |
| Meeting access | `test_security_access.py` | One meeting, owned by one User and shared with a second, is read (`getCall`, the transcript, the transcript with sentiment, the key frames with their signed links, the meeting list) by its owner, the shared user and an Admin, and by no other User. The operations that name the meeting (chat attachments, consent, cost, whiteboards, notifications, the archive) answer its owner and refuse the other User. **Identify speakers**, **Derive agenda** and **Regenerate** give the other User the same answer for this meeting as for an id that names no meeting, and tell an Admin that such an id names no meeting. Labels are changed by the owner and the shared user and not by the other User; sharing and deleting are done by the owner only; a deleted meeting is no longer returned. The web UI's identity-pool credentials read nothing from the recordings bucket, neither the owner's, an unrelated User's nor a Participant's, under the recordings prefixes or any other. `getMeetingRecordingLinks` issues links, which download the meeting's recordings, to its owner, the shared user and an Admin, and refuses the other User. |
| Other entry points | `test_security_access.py` | The WebSocket transcriber admits a genuine access token only (no parameter, a non-bearer value, an ID token, an altered or self-signed token: `401`), and refuses a `START` naming a meeting the caller does not own. The MCP API key endpoint refuses no key, a key never issued and a revoked key, and answers a meeting's transcript to its owner and shared user only. The MCP OAuth gateway refuses no token, a non-token, web UI ID and access tokens, and a self-signed token; with a token from its own app client it lists its tools and answers a meeting's transcript to its owner and shared user only, and identity written into a tool call's arguments does not change whose meetings it answers. The Virtual Participant viewer path (`/vnc/*`) answers `401` with no token and `403` with one it did not sign. The two live preview token mutations give a User the same refusal for another user's Virtual Participant as for an id that names none, without repeating the id. An MCP server's OAuth sign-in (`initOAuthFlow`, as an Admin) does not start with a token URL that is not `https://` or not on a public internet address, and starts with a provider's public `https://` token URL; saving OAuth Client Credentials (`updateMCPServerCredentials`, as an Admin) is refused with each of those token URLs and passes the token URL check with the public one (named for a server that is not installed, so nothing is saved). The identity pool gives no credentials without a login; the user pool refuses a self sign-up from outside the allowed domains. Every REST API method of the stack names an authorizer, and the stack declares no Lambda function URL. |

The role matrix and the schema are also held to each other offline, by
`lma-ai-stack/test/test_role_matrix.py` and `test_api_contract.py`, and the
helpers these modules use (token tampering, the report, the probe's pure
functions) by `integ-tests/test_security_helpers.py`.

### What the run creates and changes

The tests are written to leave the stack as they found it, also when a test
fails:

- **Users.** An Admin, three Users and a Participant for
  `test_security_access.py`, and an Admin, a User and a Participant for
  `test_role_access.py`, named `integ-rbac-<label>-<time>@<domain>` with a
  random password, created with no invitation email and deleted at the end. The
  domain is `example.invalid`, a reserved name no message can reach, unless the
  stack restricts sign-up to its `AllowedSignUpEmailDomain`, which refuses other
  domains even to an administrator; then it is the first allowed domain. Users
  and app clients with the run's prefixes that are more than two hours old,
  left by an interrupted run, are deleted when the next run starts.
- **One meeting.** Created through the meeting pipeline (a `START` on the call
  data stream) with one transcript line and one key frame, shared, changed and
  finally deleted by its owner; whatever remains is removed by its CallId. One
  small object is written under four prefixes of the recordings bucket and
  deleted.
- **App clients.** A temporary app client of the user pool is created and
  deleted. The web UI's app client has its ID token lifetime shortened to five
  minutes for one sign-in, a few seconds, and every setting is put back at once;
  the restore is itself a check, and if it fails the report gives the settings
  to restore by hand. Users signing in during those seconds get a five-minute
  ID token, which the web UI renews as usual. On a stack other runs are using
  at the same time, pass `SHARED=1` (`LMA_SECTEST_NO_CLIENT_CHANGE=1`): the
  client is left alone, and the expiry check and its control are reported as
  not run.
- **MCP API keys.** Generated by the throwaway users and revoked.
- **Mutations.** A mutation a caller is allowed to make is only ever made on the
  throwaway meeting. Every other mutation names an id that does not exist, so a
  caller that is admitted fails validation instead of changing data. The
  mutations that start work for a caller they admit (a Virtual Participant, a
  model call) are never called as such a caller.

Run it against a development or test stack. It does not need, and should not be
given, a production stack.

### Reading the report

Every check is recorded, and at the end of the run two files are written to
`scratch/api-test-results/` (ignored by git; `LMA_SECURITY_REPORT_DIR` moves
them):

- `report.md`: the counts per suite, then every check that failed or was not
  run, with what was expected, what was observed and the HTTP status and error
  the stack answered.
- `report.json`: every check, with `suite`, `subject` (the operation or entry
  point and how it was called), `caller`, `expected`, `observed`, `outcome`
  (`pass`, `fail` or `not-run`) and `detail`.

A test fails on any check it recorded that did not pass, and its assertion
message lists those checks. In CI (`CI` set, as in the scheduled run) the message
gives only the number of failed checks per suite, because the job log, the JUnit
report and the Slack summary are kept and shared, and the report written there
keeps only the suite and outcome of each check that did not pass; rerun
`make stacktest-rbac` locally to read the details. A `not-run` is not a pass: it means the condition
the check needs was absent on the stack.

Treat a failure as real until it is shown to be a test problem. The report holds
the stack's identifiers and what it answered, so keep it local: do not attach it
to an issue or a pull request (see [Reporting a result](#reporting-a-result)).

## ZAP DAST

```bash
make setup-cli-dev
.venv/bin/pip install -r integ-tests/requirements.txt
AWS_PROFILE=default make stacktest-zap STACK=<stack name> REGION=<region>
```

Needs Docker (the official ZAP image, pinned to a release in
`scripts/security/zap_scan.py`; set `ZAP_DOCKER_IMAGE` to use another). `scripts/security/zap_scan.py` runs
six ZAP scans and one set of scripted WebSocket checks, about half an hour in all
when passive:

| Target | ZAP script | Seeded with | Signed in as |
|---|---|---|---|
| `web`, the CloudFront web UI | `zap-baseline.py` | the spider | nobody (the static site) |
| `mcp`, the MCP server's API key endpoint | `zap-api-scan.py -f openapi` | a one-operation OpenAPI document (a JSON-RPC `tools/list`) | a read key the Admin generates and revokes |
| `api`, the REST API (`ApiBaseUrl`), reported as `api-admin`, `api-user`, `api-participant` and `api-anonymous` | `zap-api-scan.py -f openapi`, once per caller | an OpenAPI document made from the API specifications in `lma_api/specs` (`scripts/security/zap_api.py`): one `POST /op/<field>` per field the caller's role may call, with a placeholder value for every argument; for the caller with no credential, every field of `/op/` and `/iam/op/` | a throwaway Admin, User and Participant, each with its own ID token; and nobody |
| `ws`, the realtime WebSocket API (`RealtimeUrl`) | none: `scripts/security/ws_probe.py`, since ZAP's scans send HTTP only | handshakes without a subprotocol, without a token, with altered, unsigned, access and query-string tokens, and with each role's ID token; `ping`, `subscribe` and `unsubscribe` frames; malformed, binary and oversized frames; fields outside the caller's role, meetings that do not exist, and the subscription cap | the same three accounts |

`TARGETS=web` scans a subset. The `mcp` target is reported as not run on
a stack with `EnableMCP=false`. The `ws` checks are reported as a target in the
same shape: each check that does not hold is an alert at the check's risk, and
the checks are listed in `ws-report.md`. ZAP sends the IAM route (`/iam/op/`)
unsigned requests only, as it cannot sign with AWS Signature Version 4; the
live access tests call that route with signed requests.

**Passive by default.** ZAP's safe mode (`-S`) skips the active scan: ZAP sends
the seeded requests and the spider's, and applies its passive rules to what
comes back (security headers, Content-Security-Policy, cookies, caching,
information in responses). The `api` scans of the signed-in callers then send
the queries only. `ZAP_ACTIVE=1` runs the active scan and includes the
mutations: ZAP then sends attack payloads to every operation each role may call,
**including as an Admin**, so it can change and delete that stack's data. Use it
on a throwaway stack only, never on one somebody else uses. Each caller's active
scan stops after 40 minutes, inside its ID token's hour. The fields in
`NEVER_SCANNED` (`scripts/security/zap_api.py`) are never sent: those that call
a model or start other paid work, manage accounts, or change stack-wide
settings. The `ws` checks are the same in both modes: they send the
handshakes and frames listed above, including the malformed frames and the
altered tokens, and the only subscriptions they open are on list fields;
they send no mutation and change no data.

**WARN-only.** A finding does not fail the run. `make stacktest-zap` exits `0`
when every scan wrote its report, `2` when one wrote none (the image could not
be pulled, ZAP did not start; its log is `<target>-zap.log`) and `1` when the
stack could not be read.

### Reading the reports

Each run writes to `scratch/zap-reports/<time>/` (ignored by git;
`LMA_ZAP_REPORT_DIR` moves it), and `scratch/zap-reports/latest` points to the
newest:

- `summary.md` and `summary.json`: per target, the alert counts by risk (High,
  Medium, Low, Informational), how many rules passed, and each alert's name and
  plugin id; with `--counts-only` (the CI job) the counts alone.
- `<target>-report.html`, `.json` and `.md`: ZAP's own reports, with the
  requests and responses of each alert.

### Triage: `zap-rules.conf`

`scripts/security/zap-rules.conf` sets each rule to `IGNORE`, `WARN` or `FAIL`
(tab-separated: plugin id, action, comment). An `IGNORE`d rule is left out of the
counts. To triage a run, read `summary.md` and the HTML report and, for each
recurring alert, change the code, mark the rule `IGNORE` with the reason it does
not apply to LMA's code, or leave it `WARN`. Write the reason as a statement
about the code as it stands. Once a rule's results are clean it can be set to
`FAIL`, and the run made to gate on it; today nothing gates.

`IGNORE` applies to every target. Where a rule does not apply to one host only,
use an `OUTOFSCOPE` line instead: plugin id, `OUTOFSCOPE`, and a URL regex
(matched from the start of the URL) in place of the comment, with the reason on
a `#` line above it. ZAP leaves that rule's alerts on matching URLs out of its
own tally, and `zap_scan.py` leaves them out of the counts; the rule still
reports on the other targets.

## AWS Continuum penetration test

AWS Security Agent (AWS Continuum, the `aws securityagent` commands of the AWS
CLI) is a managed service that penetration-tests a web application on hosts whose
ownership it has verified. `make stacktest-continuum` gives it a disposable LMA
stack, deployed for the test in the maintainers' own account and deleted
afterwards. The service does the testing; the repository holds only the
orchestration (`scripts/security/continuum_pentest.py`), the proxy template, the
service's test instructions and the curation of the results.

It is run **by hand, once per release, and never in CI**, because it is billed:
a job is charged per task-hour, capped by `MAX_TASK_HOURS` (the driver requires
at least 20, the budget a full job needs). The figure the IDP accelerator's
documentation gives for the same tier is up to about 50 USD per task-hour, so a
job capped at 20 hours can cost up to about 1,000 USD, plus the disposable stack
for the hours it runs. Check the service's current pricing before a run.

```bash
make setup-cli-dev
.venv/bin/pip install -r integ-tests/requirements.txt
# The plan, with no call to AWS at all:
AWS_PROFILE=default make stacktest-continuum MAX_TASK_HOURS=20 FROM_CODE=1 DRY_RUN=1
# Everything short of the billed job; the resources are left for a later run or a teardown:
AWS_PROFILE=default make stacktest-continuum MAX_TASK_HOURS=20 FROM_CODE=1 RUN_ID=<id>
# The billed job, its export and the teardown (the same RUN_ID resumes the run above):
AWS_PROFILE=default make stacktest-continuum MAX_TASK_HOURS=20 FROM_CODE=1 RUN_ID=<id> CONFIRM=1
# After an interrupted run:
AWS_PROFILE=default make stacktest-continuum ACTION=teardown RUN_ID=<id>
```

| Variable | Meaning |
|---|---|
| `MAX_TASK_HOURS` | Required, at least 20: the billing cap passed to the service |
| `CONFIRM=1` | Start the FULL job. Without it the run stops after creating the pentest |
| `DRY_RUN=1` | Print the plan and make no call |
| `FROM_CODE=1`, `TEMPLATE_URL=<url>`, `STACK=<name>` | Deploy the stack from this checkout (`lma deploy --from-code`, with its own artifact prefix), from a published `lma-main.yaml`, or reuse an existing stack, which is never changed or deleted. With none of them the published template for the Region is deployed |
| `REGION` | Default `us-east-1` |
| `RUN_ID` | Names every resource; generated when not given, and printed |
| `TEST_SCOPE` | `WEB_APP` (default) or `GENERATIVE_AI_APP`, the service's two test scopes |
| `KEEP_AGENT_SPACE=0` | Delete the agent space, and the findings it holds, at teardown. By default it is kept |
| `NO_TEARDOWN=1` | With `CONFIRM=1`, leave everything in place after the job |

**What a run creates.** In order: the LMA stack, named after the run, with
`EnableDataRetentionOnDelete=false` so that deleting it leaves no table or bucket;
a CloudFront proxy (`scripts/security/continuum/continuum-proxy.yml`); an agent
space and a target domain for the proxy's host, verified by the HTTP route the
service names; one test account in each role (Admin, User and Participant), named
`continuum-<role>-<run id>@<domain>` with no invitation, their credentials only in
Secrets Manager; three meetings with lines from the synthetic meeting kit
(`scripts/synthetic_meetings/`), one owned by the User account and shared with the
Participant account, one owned by the User account and one by the Admin account;
an IAM role the service assumes, limited to its own logs, the run's secrets and the
run's bucket; and a private bucket holding an archive of the checkout's source, the
test instructions (`scripts/security/continuum/test-instructions.md`) and the
context documents: [User-Based Access Control](user-based-access-control.md), the
role matrix, [LMA API: REST and Realtime WebSocket](api-and-realtime.md),
[Meeting Consent](meeting-consent.md) and the threat model's
architecture, STRIDE analysis and feature files. Without `CONFIRM=1` the run stops
there.

**Why a proxy.** The service tests only hosts it has verified, and none of the
stack's own hosts (the web UI's CloudFront distribution, the REST and realtime
WebSocket APIs, the transcriber's CloudFront distribution, the MCP API Gateway and gateway) can
serve the verification file. The proxy is one CloudFront distribution with one
path per surface: `/` the web UI, `/prod/*` the REST API, `/live` the realtime
WebSocket API, `/api/*` the transcriber, `/mcp` and
`/mcp/*` the MCP API key endpoint and `/gateway/*` the MCP OAuth gateway, each
forwarded with every header but `Host` and nothing cached, so each origin answers
as it does when called directly and keeps its own authentication. A CloudFront
Function serves the verification token. The pentest names one endpoint per path;
the web UI still calls the REST and realtime APIs, the transcriber, Amazon Cognito and the other
services it uses on their own hosts, which the pentest allows by URL. No product
template is changed for the test.

**What the service is asked to do.** The test instructions describe the
architecture as reached through the proxy, then the priorities: access between the
three roles and between meetings, including sharing; the consent notice and its
record; meeting content (transcript text, chat, attachments, titles) that reaches
the meeting assistant, live guidance, summaries, whiteboards and the MCP tools; and
the transcriber and MCP endpoints. Its constraints: no load testing or high request rates,
small and few uploads, addresses at `example.com` only, and no Virtual Participant
or anything else that joins an external meeting platform. The pentest is created
with code remediation off.

**With `CONFIRM=1`** the run starts a FULL job, polls it every five minutes (giving
up, and stopping the job, two hours after the cap), and writes `jobstate.json`,
`findings-list.json` and `findings-detail.json` to `scratch/continuum/<run id>/`
(ignored by git), with access keys, session tokens, JWTs, named secrets and API
keys, and the test accounts' passwords masked. It then tears down: the stack and
any bucket named after it that remains, the build artifacts of a `FROM_CODE=1`
stack, the proxy, the secrets, the role and the context bucket. From a reused stack
it deletes only the run's accounts and meetings. The agent space and its target
domain, which hold the findings, are kept unless `KEEP_AGENT_SPACE=0`; a run that
never created a pentest has both deleted. A run id that has been torn down cannot
be resumed; start again with a new `RUN_ID`. Exit status: `0` when the job
completed and was exported (whatever it found), `1` when teardown left something
behind (which takes precedence, since what is left is billed), `2` when the run
could not complete or the job did not.

**The findings are not a verdict.** Each is triaged by a maintainer against the
role matrix and the access document. The export describes each finding in detail,
so it stays under `scratch/` and goes nowhere else: not into an issue, a commit, a
pull request or the CHANGELOG. A confirmed finding is fixed with neutral commit,
pull request and CHANGELOG text that describes the control now in place, as
[Reporting a result](#reporting-a-result) requires. Once the fixes have merged, the
maintainer writes `dispositions.json` beside the export, mapping each finding id to
`{"status": "fixed", "pr": <number>}` or `{"status": "accepted", "reason": "<one
line, 120 characters at most>"}`, for every finding the service did not mark a false
positive, and records the counts in the release snapshot (see
[Release snapshots](#release-snapshots)). `dispositions.json` stays with the export
under `scratch/`; only counts are published.

## Running everything

```bash
AWS_PROFILE=default make security-results                                  # offline
AWS_PROFILE=default make security-results STACK=<stack name> REGION=<region>  # and live
```

Offline it runs SRT (`make srt-setup srt-scan`) and the static role checks.
With `STACK` it also runs `make stacktest-rbac` and a passive
`make stacktest-zap`. Every step runs even when an earlier one fails. The
summary, with each step's outcome, time and counts, is written to
`scratch/security-results/summary.md` and `summary.json`, and each step's output
to `<step>.log` beside them.

## Release snapshots

Each release commits a published record of its security test results, in
[`security/test-results/<version>/`](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/tree/develop/security/test-results):
`summary.md` to read and `summary.json` with the same content for tools. A
snapshot holds **counts only**:

| Section | What it gives |
|---|---|
| Provenance | the release version (`VERSION`), the date the snapshot was written, the tested stack's version (from its template description), and for each test the date it was measured and the commit its tests ran from, or `not recorded` |
| SRT | findings by priority (Critical, High, Medium, Low, Info) and status (Open, Reopened, Suppressed, Resolved); how many suppressed findings have a recorded decision in `.srt/suppressions.json`, and how many have none |
| Static role checks | tests passed, failed, errored and skipped |
| Live access tests | checks passed, failed and not run in each suite of [What is checked](#what-is-checked), and the reason given for each check not run |
| ZAP DAST | the scan mode, and per target (`web`, `mcp`, `api-<caller>`, `ws`) ZAP's rule outcomes (PASS, WARN, FAIL, IGNORE, INFO) and the alert counts by risk after the triage in `zap-rules.conf` |
| Not run in this snapshot | every test that did not run, with the reason, and the active ZAP scan when the scan was passive |
| What these tests do not exercise | the scope limits in [What these tests do not exercise](#what-these-tests-do-not-exercise) |
| AWS Continuum penetration test (`continuum.md` beside the summary, and a row of the summary's results) | the run date, the job status, the task hours used and the cap, whether the cap ended the job, findings reported and marked false positive, the rest by risk level and by validation status, and how many were fixed and how many accepted; nothing per finding (not its kind, the pull request that addressed it or a reason); `not run` when no triaged export was given |

It never names an alert, a finding, an operation that was called or what it
answered, a URL, a host, an account, a Region or a stack. The detail stays in the
local reports, as [Reporting a result](#reporting-a-result) requires.

**Reading a snapshot.** A test that did not run is listed as not run rather than
left out, and a check not run is not a pass. Compare the measured dates: a
snapshot can be curated from runs made on different days, and each test shows its
own. A ZAP alert count is not a failure (the scan is WARN-only); a non-zero
`FAIL` rule count or a failed access check is. SRT's *Open* column is what
remained unreviewed when the scan ran; *Suppressed* findings each carry a reviewed
decision. The stack's version says which release the live tests and the ZAP scan
ran against; a development stack shows a development version such as
`0.4.1.dev1`.

**Producing one.** For a release, on the release commit and against a
non-production stack built from it:

```bash
AWS_PROFILE=default make security-results STACK=<stack name> REGION=<region> SNAPSHOT=1
```

This runs the whole set and writes the snapshot of that run's reports;
`make security-snapshot` curates reports already on disk instead. Add
`CONTINUUM_DIR=scratch/continuum/<run id>` (and `CONTINUUM_TASK_HOURS_USED=<hours>`,
from the service console, since the export does not carry it) to record a triaged
Continuum export; the curator reads only the enumerated fields of each finding and
refuses, writing nothing, while any finding that is not a false positive has no
disposition.
`scripts/security/curate_snapshot.py` reads only the fields above from the raw
reports and refuses to write anything (exit 1) when its output matches the shape
of a URL, host name, ARN, account id, pool id, email address or local path, uses
ZAP alert wording, or contains any string from the raw reports, such as an alert
name, a finding's text or the stack name. It also refuses a snapshot that records
a failed check or test or a ZAP `FAIL` rule until `ALLOW_FAILURES=1` is given,
which is for after the failure has been reported and handled as
[Reporting a result](#reporting-a-result) describes. An existing version's
snapshot is not overwritten unless `REPLACE=1` is given. Read the snapshot before committing it;
the steps are in the
[`curate-security-results`](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/develop/.claude/skills/curate-security-results/SKILL.md)
skill.

## Schedule

| What | Where | When |
|---|---|---|
| Static role checks, and the unit tests of the live tests' helpers and of the ZAP tooling | the **Lint and unit tests** check (`.github/workflows/code-checks.yml`, `code_checks` in `.gitlab-ci.yml`) | every pull request that touches them; every push to `develop` and `main` |
| SRT | `srt_security_review` in `.gitlab-ci.yml` | GitLab merge requests |
| Live access tests | `nightly_integ_tests` (`make integ-tests-nightly`), which runs every module of `integ-tests/` | every night, against `lma-integtest1` after the nightly deploy |
| ZAP DAST, passive | `zap_dast` in `.gitlab-ci.yml` | a weekly pipeline schedule, or by hand |
| AWS Continuum penetration test | `make stacktest-continuum`, on a maintainer's machine | by hand, once per release; no CI job or schedule runs it. Its driver's offline tests run in the **Lint and unit tests** check |

The live tests are not run on pull requests: they need AWS credentials and a
deployed stack, which pull request CI does not have, and the nightly run tests
`develop` after every merge. ZAP is not run on pull requests or nightly either,
for the reasons the IDP project gives for its scan: it takes up to half an hour,
and what it reports is about the deployed stack rather than about a change, so
once a week is enough to see a regression in headers or responses, and a scan
can be run by hand after a change to them.

To set up the ZAP schedule in GitLab, add a pipeline schedule on `develop` with
the variable `ZAP_DAST` = `true`, weekly, and without `NIGHTLY_INTEG`, so the
nightly deploy does not run with it. It uses the same `AWS_CREDS_TARGET_ROLE`
as the nightly jobs ([Scheduled Integration Tests](scheduled-integration-tests.md)).
To run it by hand (on `develop` only), start a pipeline on `develop` from **Build › Pipelines › Run
pipeline** and play the `zap_dast` job. It runs the ZAP image as the job image
(these runners have no Docker daemon), scans passively, prints counts only, and
keeps only the counts (`summary.md` and `summary.json`, written with
`--counts-only`) as the job's artifacts for a month: job logs and artifacts are
treated as public, so ZAP's own reports stay on the runner. Run
`make stacktest-zap` locally to read the alerts. It never runs an active
scan: `lma-integtest1` is shared with the nightly run.

## What these tests do not exercise

So that a green run is not read as more than it is:

- **Subscriptions** are held to the role matrix by the schema contract test
  only; no live test opens one.
- **The ASR MicroVM sessions** the transcriber opens and the **MicroVM viewer
  tokens** are not called directly; they are reached only through the
  operations above. The **Virtual Participant launch** state machine is reached
  through `startVirtualParticipant`; `test_vp_launch_access.py` checks that the
  web UI's identity pool credentials are refused it, and who may start, list
  and cancel a Virtual Participant.
- **The browser extension and the Desktop Capture App** are clients of the
  entry points tested here; their own code is covered by their unit tests.
- **Token revocation after sign-out**, **TLS protocol versions** and **rate
  limits** are not tested.
- **ZAP sends HTTP requests only.** The realtime WebSocket API is covered by
  scripted checks (`ws_probe.py`) rather than by ZAP's rules, and the WebSocket
  transcriber is not scanned; the live access tests call both.

## Reporting a result

This repository is public. If a run shows that a control does not behave as
documented, do not describe it in an issue, a pull request, a commit message or
the CHANGELOG. Report it through the channel in
[CONTRIBUTING.md](../CONTRIBUTING.md#security-issue-notifications), and keep the
reports, which name the stack and what it answered, local.
