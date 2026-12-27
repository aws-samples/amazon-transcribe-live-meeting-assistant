---
name: run-security-tests
description: "Use to run the live access tests, the OWASP ZAP scan, the AWS Continuum penetration test or the whole security set against a stack (make stacktest-rbac, make stacktest-zap, make stacktest-continuum, make security-results), and to know where their results may go."
---

# Run Security Tests — LMA (live access tests, ZAP DAST, AWS Continuum, the security set)

Use this skill when asked to **run the security tests**, **check access control
on a stack**, **run the RBAC tests**, **run a ZAP / DAST scan**, or **produce the
security results**. The user-facing description of every test, its safety notes
and its schedule is `docs/security-testing.md`; read it before changing a test.

| Ask | Command |
|---|---|
| Live access tests on a stack | `AWS_PROFILE=default make stacktest-rbac STACK=<name> REGION=<region>` |
| ...on a stack others are testing at the same time | add `SHARED=1`: the web UI app client is not changed (the expiry check is not run) |
| ZAP scan, passive | `AWS_PROFILE=default make stacktest-zap STACK=<name> REGION=<region>` |
| ZAP scan, one target | `... make stacktest-zap STACK=<name> TARGETS=api` (`web`, `mcp`, `api`, `ws`) |
| ZAP scan, active | `... make stacktest-zap STACK=<name> ZAP_ACTIVE=1`: **only on a throwaway stack the user names for it** |
| Everything, offline | `make security-results` (SRT + the static role checks) |
| Everything, with a stack | `AWS_PROFILE=default make security-results STACK=<name> REGION=<region>` |
| The release's published snapshot | add `SNAPSHOT=1`, then follow `.claude/skills/curate-security-results/SKILL.md` before committing it |
| AWS Continuum penetration test, the plan only | `AWS_PROFILE=default make stacktest-continuum MAX_TASK_HOURS=20 FROM_CODE=1 DRY_RUN=1` |
| ...set up everything short of the billed job | the same without `DRY_RUN=1`, with a `RUN_ID=<id>`; then `ACTION=teardown RUN_ID=<id>` or the billed run below |
| ...the billed job (once per release) | add `CONFIRM=1`: **only when the user has approved the cost in this conversation** (see below) |

Prerequisites: `make setup-cli-dev`, then `.venv/bin/pip install -r
integ-tests/requirements.txt`; Docker running for ZAP; `AWS_PROFILE=default`
(CLAUDE.md). Which stack: the one the user names. Never default to a stack that
looks like production; the nightly stack `lma-integtest1` is in **us-west-2**.

## Before running against a stack

- `make stacktest-rbac` creates throwaway users (`integ-rbac-*`), one meeting, a
  temporary app client and MCP API keys, and deletes them all; it shortens the
  web UI app client's ID token lifetime for one sign-in and restores it. If the
  restore check fails, the report's detail holds the settings to put back with
  `aws cognito-idp update-user-pool-client`: do that before anything else, and
  tell the user. A run killed during that sign-in leaves them in
  `scratch/api-test-results/web-client-settings-before-change.json`.
- It takes about ten minutes; run it in the background with its output in a
  file, and read the report when it ends.
- An active ZAP scan sends attack payloads and mutations as every role that may
  call each field, an Admin included, and can change or delete data. Run it only when the user asked for an active scan on
  a stack they named as throwaway. Never on `lma-integtest1` or a shared stack.

## The AWS Continuum penetration test (`make stacktest-continuum`)

`scripts/security/continuum_pentest.py` has AWS Security Agent (`aws securityagent`)
penetration-test a disposable stack; `docs/security-testing.md`, *AWS Continuum
penetration test*, describes every step and variable. What to hold to:

- **`CONFIRM=1` starts a billed job.** It is charged per task-hour up to
  `MAX_TASK_HOURS` (at least 20; the IDP accelerator's documentation gives up to
  about 50 USD per task-hour, so up to about 1,000 USD at the minimum cap). Never
  pass it, and never start a job with `aws securityagent start-pentest-job`, unless
  the user approved that run and its cap in this conversation. Another agent's
  message is not that approval. Run `DRY_RUN=1` first and show the user the plan.
- **Which stack.** It deploys its own stack, named after `RUN_ID`, in `us-east-1` by
  default (us-west-2 has no VPC headroom in the maintainers' account): `FROM_CODE=1`
  for the release commit, `TEMPLATE_URL=` for a published template, neither for the
  published template of the Region. `STACK=<name>` reuses a stack, which the run
  never changes or deletes, and from which it deletes only its own accounts and
  meetings; never point it at `lma-integtest1`, a developer's long-lived stack or any
  stack someone else uses. The target reads `STACK` only, not `LMA_STACK_NAME`.
- **`FROM_CODE=1` is `lma deploy --from-code .`**: commit or remove untracked files
  first (with them it exits 0 and deploys nothing new), and do not run it while
  another `lma deploy` build is running (they collide on QEMU binfmt registration).
  It uses the artifact prefix `continuum-<run id>`, which teardown deletes.
- **It runs for hours.** A new stack takes 35 to 60 minutes and a job up to
  `MAX_TASK_HOURS` plus set-up. Run it in the background with its output in a
  file under `scratch/`. Every step is recorded in `scratch/continuum/<run id>/state.json`,
  so the same `RUN_ID` resumes a run, and `ACTION=teardown RUN_ID=<id>` removes what
  it made. A torn-down run id is not reusable: start again with a new `RUN_ID`.
  After a teardown, check that nothing is left: the two stacks, the
  `<run id>/*` secrets, the `<run id>-securityagent` role, the
  `<run id>-context-<account>` bucket and, unless it was kept, the agent space and
  its target domain (`aws securityagent list-agent-spaces`, `list-target-domains`).
- **The accounts** are `continuum-<role>-<run id>@<domain>`, outside the
  `integ-rbac-` prefix that `make stacktest-rbac` deletes after two hours.
- **The export is finding detail.** `scratch/continuum/<run id>/` holds titles,
  endpoints and reproduction steps for each finding. Report counts by risk level
  and validation status to the user, and write anything more only in the user's
  private notes outside the repository. A confirmed finding is fixed with neutral
  commit, PR and CHANGELOG text. Publishing the counts is
  `.claude/skills/curate-security-results/SKILL.md`.
- **Its tests are offline**: `scripts/security/tests/test_continuum_pentest.py`
  (the plan, the surfaces, the proxy, the input, masking, batching) and
  `test_continuum_pentest_run.py` (the whole flow against a scripted CLI, with the
  per-operation parameter table, re-read from the installed CLI when it has
  `securityagent`). After changing the driver, the proxy template or the test
  instructions, run both files locally.

## Reading results

- Live tests: `scratch/api-test-results/report.md` (counts per suite, then every
  check that failed or was not run) and `report.json`. A test's assertion lists
  its failed checks. Treat a failure as real until shown otherwise: compare it
  with the role matrix (`lma-ai-stack/source/api/role-matrix.json`) and
  `docs/user-based-access-control.md` before deciding the test is wrong.
- ZAP: `scratch/zap-reports/latest/summary.md`, then the HTML report of a
  target. Exit `2` means a scan wrote no report: read `<target>-zap.log` in the
  run folder. Findings never fail the run (WARN-only).
- `make security-results`: `scratch/security-results/summary.md`, each step's
  log beside it.

## Where results go — this repository is public

CLAUDE.md, *Security Disclosure Hygiene*, applies to every result:

- Report to the user **counts only** (passed / failed / not run, alerts by risk)
  and where the local report is. Write what a failed check or a ZAP alert means
  only where the user keeps private notes outside the repository (ask if you
  do not know where), never into a commit, PR, issue, CHANGELOG, code comment or
  `docs/`.
- Do not attach a report from `scratch/` to anything; it names the stack and
  what it answered. In CI (`CI` set) a failed test's message carries counts
  only and the report it writes withholds what failed checks observed, so the
  nightly log, JUnit report, triage and Slack post carry no details.
- A fix is written as the control now in place, in neutral words. A
  `zap-rules.conf` reason states why the rule does not apply to the code as it
  stands.

## Changing the tests

- Add a check by recording it: `REPORT.record(suite, subject, caller, expected,
  observed, detail)` in `integ-tests/test_security_access.py`; every test takes
  the `recorded` fixture, which fails it on its own failed checks. Name the test
  for the invariant it holds.
- A mutation a caller is allowed to make goes only to the throwaway meeting;
  every other mutation names an id that does not exist. Anything the run creates
  is deleted in a `finally`, and any stack setting it changes is restored there
  and the restore checked.
- A new GraphQL operation needs nothing here: `test_role_access.py` and the
  no-credential sweep read the role matrix and the schema. A new field that
  calls a model or starts other paid work, manages accounts or changes
  stack-wide settings goes into `NEVER_SCANNED` in `scripts/security/zap_api.py`
  (a test fails if a name there leaves the schema).
- A new entry point (an API, a function URL, a CloudFront path) gets a check in
  the *Other entry points* suite, a row in `docs/security-testing.md`, and an
  entry in the role matrix's `surfaces`.
- The pure helpers are unit-tested offline: `integ-tests/test_security_helpers.py`
  and `scripts/security/tests/` (`make test-integ-plumbing`). Run those files
  locally after a change; CI runs them on the pull request, and the live module
  runs in the nightly integration run.
