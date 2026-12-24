---
name: release-validation
description: "Use for 'validate the release', 'validate <x.y.z>' or 'run all the tests': run every LMA test tier, offline and live, against a release candidate (or a published release) in a fixed order, ask once whether the billed AWS Continuum penetration test runs, and write the validation record."
---

# Release Validation — LMA (every test tier, one request)

Use this skill when the owner says **"validate the release"**, "validate 0.4.2",
"run all the tests", "run the full battery", or "is the release good?". It is the
umbrella over the per-tier skills: it fixes the tier list, the order, which stacks
to use, what each tier must show to pass, and the shape of the validation record.
The per-tier skills stay the authority for how each tier is run; read each one when
you reach its tier.

The tier list is the deliverable, so do not ask which tiers to run. A release is
validated when every tier below has a row in the record, including the ones that
could not run, each with its reason. Ask only for what cannot be inferred (see
**Inputs**), and always ask the Continuum question.

This skill validates; it does not prepare, fix or publish.
[prep-develop-for-release](../prep-develop-for-release/SKILL.md) makes the release
candidate, [release](../release/SKILL.md) publishes it, and a defect found here is
fixed through an ordinary pull request to `develop`
([fix-single-issue](../fix-single-issue/SKILL.md)), after which the tiers the fix
affects run again.

## The tiers, and what each is the only source of

| | Tier | What it proves | Per-tier skill |
|---|---|---|---|
| A | Offline gates: the CI battery's result on the candidate commit, plus every check CI does not run | the tree builds, lints and passes its unit suites; the container images build; nothing CI skips is broken | [code-review](../code-review/SKILL.md), [dependabot-prs](../dependabot-prs/SKILL.md) |
| B | Agent capability review (read-only) | what each model can read, receive and send matches the code | [agent-capability-review](../agent-capability-review/SKILL.md) |
| C | Integration suite, default set, as the nightly runs it, on the candidate stack | the deployed stack works end to end, with no test skipped for a missing credential or dependency | [integ-tests](../integ-tests/SKILL.md) |
| D | Integration suite, every opt-in suite | the features whose tests change deployment-wide settings, use a browser, or take minutes of model calls | [integ-tests](../integ-tests/SKILL.md) |
| E | Live meetings: Virtual Participant joins on real platforms | the VP joins, transcribes and leaves on Zoom, Google Meet and the other platforms | [integ-tests](../integ-tests/SKILL.md) |
| F | In-place upgrade from the previous release, with web UI availability polled during the update | a customer's update applies, keeps their meetings and configuration, and what the web UI does while it runs | [test-upgrade](../test-upgrade/SKILL.md) |
| G | Security: SRT, static role checks, live access tests, passive ZAP, active ZAP | access control on the deployed API surface, and the static scan of the tree | [run-security-tests](../run-security-tests/SKILL.md), [srt-security-scan](../srt-security-scan/SKILL.md) |
| H | AWS Continuum penetration test (**billed; ask every run**) | an outside, managed attacker's view of the deployed web UI and APIs as each role | [run-security-tests](../run-security-tests/SKILL.md) |
| I | Security snapshot | the counts-only public record of tiers G and H | [curate-security-results](../curate-security-results/SKILL.md) |
| J | ASR engine: the shipped bundle against Amazon Transcribe, and every bundle when the engine changed | transcript quality (WER) and cost of the MicroVM engine on this release | [asr-benchmark](../asr-benchmark/SKILL.md) |
| K | Load: concurrent meetings with the load simulator | the stack holds a modest concurrent load without errors | (none; `utilities/load-simulator/README.md`) |
| L | Clients: browser extension and Desktop Capture App, automated part and the owner's manual pass | the clients users install still work against this release | (none; `docs/browser-extension.md`, `docs/desktop-capture-app.md`) |
| M | Post-publish check, after `make release` | the published template is this release and deploys | [release](../release/SKILL.md) |

Tiers A to L run on the **release candidate** before `make release`; tier M runs
after it. Teardown is a step of its own at the end and is reported like a tier.

## Where this sits in the release

1. [prep-develop-for-release](../prep-develop-for-release/SKILL.md) Steps 0 to 5 on
   `release/<x.y.z>`: version stamped, CHANGELOG cut, solution profile reviewed.
   Commit those files and push the branch, opening the release pull request as a
   draft (prep's Step 8 commit, without the snapshot). That commit is the
   **release candidate**. Because it changes `VERSION`, the pull
   request's `Code Checks` run is a full run (`VERSION` is classified as
   `shared` in `scripts/ci/changed_areas.py`): its `Lint and unit tests` job runs
   every step, which is tier A's evidence.
2. **This skill**, tiers A to L, against stacks built from that commit. Tier I
   writes `security/test-results/<x.y.z>/`, which is prep's Step 6.
3. Prep Step 8: the snapshot is committed on the release branch as a second
   commit and the pull request is marked ready and merges; then prep Step 9. Prep
   Step 7's checks are tier A's, so they need not run twice.
4. [release](../release/SKILL.md): `make release`. It merges `develop` into `main`,
   not the release branch, so what is released is `develop` as it stands then. Between
   the validated candidate and `make release`, `develop` takes no merge other than the
   release pull request; anything that must merge in that window is validated (the
   tiers it can affect run again on it, by the rule below), and anything else is held
   unmerged until after `make release`. Before handing over to the release skill, check that `develop` is the
   validated tree:

   ```bash
   git fetch github develop
   git diff --stat <release branch head> github/develop
   ```

   The release branch head is `release/<x.y.z>` after prep Step 8 (the snapshot
   commit, or the candidate commit when no snapshot was written). The diff is
   empty, or shows only `CHANGELOG.md` where the release pull request's merge
   resolved it (tier H's fix entries, for example). Read that hunk
   (`git diff <release branch head> github/develop -- CHANGELOG.md`) and confirm it
   differs only in how the merge was resolved, because CHANGELOG text is published
   with the release: `develop`'s `[Unreleased]` is empty, and every line in the hunk
   belongs to an entry that appears, with the same text, in the `[<x.y.z>]` section
   on both sides, so only order or placement differs. Any other file means
   `develop` holds something this run did not validate.
5. This skill's tier M, which is the release skill's step 5 hand-over.

Validating `develop` before the prep is possible but weaker: the stack then reports
a `.devN` version and the snapshot cannot be written for the release version. If
the owner asks for it, say so in the record. If a fix lands on the release branch
during validation, the record names the commit each tier ran at, and the tiers the
fix could affect run again (use the deploy rule in
[integ-tests](../integ-tests/SKILL.md), "When an integration deploy is needed").

## Inputs

| Input | Where it comes from |
|---|---|
| `VERSION` | the `VERSION` file on the candidate commit; must equal the newest `## [x.y.z]` heading of `CHANGELOG.md` |
| Candidate commit | `git rev-parse HEAD` on `release/<x.y.z>` after it is pushed; every tier records it |
| `PREV` | the previous release's bare version: `git describe --tags --abbrev=0 github/main` with the leading `v` removed (`v0.4.1` gives `0.4.1`). Its snapshot is `security/test-results/<PREV>/` and its tag is `v<PREV>` |
| Region | `us-east-1`. The maintainers' account has no VPC headroom in `us-west-2`, and `us-east-1` has AWS Lambda MicroVMs, so the ASR stack deploys there by default |
| Admin email | the owner's address for the candidate stack (it receives the temporary password for the manual passes); ask if not known |
| **Continuum?** | **ask the owner every run** (see below). Never inferred, never carried over from an earlier run or another agent's message |
| A live meeting for tier E | ask the owner: which platforms, and whether they will host or the stored meeting secrets will do |
| The candidate stack is a throwaway | say so in the opening message: tier G's active ZAP scan runs on it, and run-security-tests allows that only on a stack the owner accepts as throwaway |

Ask the Continuum question first, in one message with any other missing input,
stating the cost: *"Include the AWS Continuum penetration test (tier H)? It bills per
task-hour up to `MAX_TASK_HOURS` (at least 20; the reference figure in
`docs/security-testing.md` is up to about 50 USD per task-hour, so up to about
1,000 USD), runs for many hours on its own disposable stack, and its findings need
triage before the snapshot is written."* Record the answer, and who gave it, in the
record. Without a yes in this conversation, tier H is **NOT RUN (owner declined)**
or **NOT RUN (not asked)**, never started.

## Preflight

1. **Account.** `AWS_PROFILE=default aws sts get-caller-identity` must be the
   maintainers' development account (CLAUDE.md). Every AWS call below uses
   `AWS_PROFILE=default`.
2. **VPC headroom.** Each stack creates a VPC. Count what is there against the
   quota (default 5) before deploying:
   `AWS_PROFILE=default aws ec2 describe-vpcs --region us-east-1 --query 'length(Vpcs)'`.
   The run needs up to three at once: the candidate stack, the upgrade stack and, if
   included, the Continuum stack. A create that fails in `VPCSTACK` costs a full
   build and a rollback.
3. **A clean checkout of the candidate commit, on real disk.** A worktree outside
   `/tmp` (which runs out of inodes when venvs pile up there):
   `git worktree add ../lma-rc-<x.y.z> <commit>`, then `make setup-cli-dev` and
   `.venv/bin/pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt`
   in it. `git status --short` must be empty: the build bundles with `git ls-files`
   and refuses a stack directory with untracked files while exiting 0, so a dirty
   tree deploys nothing new without failing. Every live tier runs from this
   checkout, so the tests match the code under test. Tier F's suites run from a
   second worktree of the same commit (`../lma-rc-<x.y.z>-upg`, set up with the same
   `git worktree add`, `make setup-cli-dev` and `pip install` lines), because the
   suites write their reports under the checkout's `scratch/`, and two stacks
   tested from one checkout overwrite each other's. Paths under `scratch/` below
   are in the candidate checkout, except the record and the state file, which live
   in the main checkout.
4. **Stacks you may and may not use.** Create new ones, named for the run:
   `lma-rc-<xyz>` and `lma-upg-<xyz>`, where `<xyz>` is the version without its dots
   (`lma-rc-042` for 0.4.2), because a CloudFormation stack name allows only letters,
   digits and hyphens. `<x.y.z>` stays in worktree directories, the artifact prefix,
   secret names and file names, where dots are fine. Never use `lma-integtest1`: it belongs to
   the nightly pipeline, which updates and tests it on a schedule. Never take over a
   developer's long-lived stack without the owner saying so in this conversation.
   Never point anything at a stack that looks like production.
5. **Tell the owner the budget before the first deploy.** Wall clock: a stack create
   takes 35 to 60 minutes; tiers C and D take about three hours together on one
   stack because the opt-in suites must run one at a time; tier F is about two hours;
   tier J is about 40 minutes with no bundle switch and 25 more per switched bundle;
   tier H, when included, is `MAX_TASK_HOURS` plus about an hour of set-up. Spend:
   the stacks for the hours they run, Bedrock and Transcribe calls in tiers C to E
   and J (each opt-in row in `integ-tests/README.md` says how many model calls), and
   tier H's cap.
6. **A state file.** Start `scratch/release-validation/<x.y.z>.md` (the record, see
   **The validation record**) and a `scratch/release-validation/<x.y.z>-state.md`
   listing every stack, user, secret, artifact prefix and background process the run
   creates, as it creates them. Teardown works from that list.

On a shared host, run the one publish below and the offline tier's heavy targets
on the remote runner (`docs/remote-runner.md`), and keep every deploy from the
template URL local (they build nothing):

```bash
python3 scripts/remote_run.py deploy --repo ../lma-rc-<x.y.z> -- \
  lma publish --source-dir . --prefix lma-rc-<x.y.z> --region us-east-1 --force \
  > ../lma-rc-<x.y.z>/scratch/release-validation/publish.log 2>&1
make remote TARGET="<targets>"
```

Do not use `make remote-deploy` for the candidate stacks: it rebuilds every stack
per deploy, so the stacks would not run identical artifacts. Remote builds do not
share a host, so the one-build-at-a-time rule below applies only to builds on this
host.

## Build once, deploy three times

Build the candidate once and deploy every stack from the same template, so the
stacks run identical artifacts and only one container build runs on the host:

```bash
cd ../lma-rc-<x.y.z> && mkdir -p scratch/release-validation
AWS_PROFILE=default .venv/bin/lma publish --source-dir . --prefix lma-rc-<x.y.z> \
  --region us-east-1 --force > scratch/release-validation/publish.log 2>&1
```

Read the template URL from the summary at the end of the log; that URL is the
candidate template from here on. Never publish to that prefix again during the run:
every stack's nested `TemplateURL` points into it, and the ASR benchmark refuses to
switch bundles when what a URL points to has changed since the deploy. Two
simultaneous builds on one host collide on QEMU binfmt registration, so if anything
else builds (a Continuum `FROM_CODE=1` run, another session's `lma deploy
--from-code`), start the second only after the first has logged
`lma-ai-stack — Done`.

The candidate stack, with the parameters the suites need beyond the defaults:

```bash
AWS_PROFILE=default .venv/bin/lma deploy --stack-name lma-rc-<xyz> --region us-east-1 \
  --template-url <candidate template URL> --admin-email <owner email> \
  -p EnableVoiceEnrollment=true -p EnableDataRetentionOnDelete=false --wait
```

`EnableVoiceEnrollment=true` lets the voice enrollment test run instead of skipping;
`EnableDataRetentionOnDelete=false` lets teardown leave nothing behind. Everything
else stays at its default (video recording and the ASR MicroVM stack are on by
default). Record the parameter set.

**A test user for the suites.** The suites read a Cognito user from
`LMA_TEST_USER_SECRET_ID`; the nightly's secret belongs to `lma-integtest1`'s user
pool in `us-west-2` and does not work here. Create a throwaway regular user in the
candidate's pool and a secret for it in the same Region, keeping the password out of
the chat and the logs:

```bash
umask 077
AWS_PROFILE=default .venv/bin/python scripts/ux_test_session.py setup lma-rc-<xyz> --group User \
  --region us-east-1 > scratch/release-validation/rc-user.json
# Write {"username": <email>, "password": <password>} from that file to a second umask-077
# file outside the repository, then create the secret from the file, so the password
# never appears on a command line:
#   aws secretsmanager create-secret --region us-east-1 \
#     --name lma/release-validation/<x.y.z>/cognito-user --secret-string file://<that file>
# Delete both files. Teardown: the printed teardown command, then
#   aws secretsmanager delete-secret --secret-id <name> --force-delete-without-recovery
# so a later validation of the same version can reuse the name.
```

## Order of the run

1. Preflight, and the one message with the Continuum question and any missing input.
2. Start the build, detached. While it runs: tier A's local checks, tier B, and the
   upgrade stack's FROM deploy (the published template; no build).
3. When the build is done: tier H's dry run, then its billed run if approved (it is
   the longest pole, so it starts first), and the candidate stack's deploy. Both are
   CloudFormation work only, so they overlap safely.
4. While the candidate deploys: tier F's baseline on FROM.
5. On the candidate stack, one at a time: the test user; tier C; tier D's suites;
   tier E's unattended tests (and the owner's hosted ones when they are free);
   tier G's `make security-results`, then copy its reports; tier J with the shipped
   bundle; tier K; tier G's active ZAP scan; tier J's bundle comparison if the engine
   changed (it updates the stack, so it goes last).
6. Tier F: update the upgrade stack to the candidate template with the poll
   running, then the comparison. This is a different stack, so it can run alongside
   step 5.
7. Tier L's manual pass whenever the owner is free, but not while a deletion suite of
   tier D is running on the stack they would use.
8. When tier H's job ends: triage with the owner, fixes through pull requests,
   `dispositions.json`, then tier I. Without tier H, tier I follows step 5.
9. Tear down the candidate and upgrade stacks, their users and secrets, the
   events control rule, the poll and the Continuum resources (see **Teardown**),
   except the upgrade stack, its user and its secret when it is kept for tier M.
   Keep the candidate worktree: it holds the uncommitted snapshot.
10. Prep Step 8 in the candidate worktree (the snapshot commit), then prep Step 9.
    Then remove the worktrees.
11. Write the record's rows for tiers A to L and the report.
12. After `make release`: tier M on its own stack or the kept upgrade stack, delete
    that stack (with the upgrade stack's user and secret when it was kept), and finish the
    record's tier M and Teardown rows.

## The tiers in detail

Every row is mandatory. A tier that cannot run is **NOT RUN, with the reason**. Long
commands run detached and are polled (see **Operating a multi-hour run**).

### A. Offline gates

**CI is the authority for the battery it runs.** Do not re-run `make test`, `make
lint` or the suites locally. Confirm the candidate commit's run instead:

```bash
gh run list -R aws-samples/amazon-transcribe-live-meeting-assistant \
  --workflow code-checks.yml --commit <candidate sha> \
  --json event,headBranch,conclusion,url,databaseId
gh run view <databaseId> -R aws-samples/amazon-transcribe-live-meeting-assistant \
  --json jobs --jq '.jobs[] | select(.name == "Lint and unit tests") | .conclusion'
```

Pass: a `Code Checks` run on that SHA whose `Lint and unit tests` job concluded
`success`, and whose job summary says every step ran (a full run). The release pull request's run is full
because of `VERSION`; a `push` run on `develop` for an ancestor is evidence only for
the part of the tree the prep did not change. The same workflow's `Desktop app
(Windows)` and `Desktop app (macOS)` jobs build both clients and run their
`--selftest`; record their result for tier L. GitLab's `code_checks` job mirrors the
GitHub one, and its `srt_security_review` job runs only on GitLab merge requests, so
SRT is covered by tier G, not by CI.

**Then run what CI does not**, from the candidate checkout (CLAUDE.md, "Testing"):

| Check | Command | Pass |
|---|---|---|
| Container images build as CodeBuild builds them | `make docker-build-check-all` (Docker running) | exit 0 |
| VP MicroVM launch path against a local container | `make test-vp-microvm-e2e` | exit 0 |
| Python type check | `make lint-mypy` | exit 0, or the same errors as on `PREV` (compare, report the delta) |
| Python security lint | `make lint-bandit` | no finding above what `PREV` reported; findings stay out of the record's public parts |
| Requirements files CI never installs | for each `requirements.txt` under `lma-ai-stack/source/lambda_functions/`, `lma-ai-stack/source/lambda_layers/` and `lma-meetingassist-setup-stack/boto3_layer/`: `python3 -m venv <dir> && <dir>/bin/pip install -r <file>` in a scratch venv outside `/tmp` | every file resolves and installs |
| Browser extension lockfile (advisory) | `cd lma-browser-extension-stack && npm ci` | record whether it passes. CI and the in-stack CodeBuild build use `npm install` on purpose (the comment above the browser extension steps in `.github/workflows/code-checks.yml`), so a failure here is a lockfile-drift finding to fix as [dependabot-prs](../dependabot-prs/SKILL.md) describes, not a FAIL of tier A |
| Documentation site builds | `make docs-build` | exit 0 (`make release` deploys it; a break there is found after publishing) |
| Solution profile, release rules on | `make solution-profile-check` | release rules ON and passing |
| Release tooling | `python3 -m pytest -q scripts/tests/test_release.py` | pass |
| Line coverage, measured | `make test-coverage` | the per-component table; compare with `docs/test-coverage.md` and `PREV`'s record. It is advisory (no floor fails a build), so a component reported BELOW its floor in `scripts/coverage_floors.json` is a finding, not a failure |

`make lint-cfn` and the browser extension's Playwright smoke test
(`make test-browser-extension-e2e`) are steps of the CI run, so they are covered by
its result; run them locally only to investigate a failure.

### B. Agent capability review

Follow [agent-capability-review](../agent-capability-review/SKILL.md) on the
candidate commit. It is read-only and makes no AWS call, so it runs in parallel with
the first deploy. Its findings go only to the owner's private notes outside the
repository; the record carries counts (surfaces reviewed; claims verified, inferred,
unverified; differences from the last review).

### C. Integration suite, default set

What the nightly runs, against the candidate stack, with the nightly's opt-ins:

```bash
cd ../lma-rc-<x.y.z>
.venv/bin/pip install -r lma-browser-extension-stack/e2e/requirements.txt
.venv/bin/python -m playwright install --with-deps chromium
AWS_PROFILE=default AWS_DEFAULT_REGION=us-east-1 PYTHONUNBUFFERED=1 \
  LMA_TEST_USER_SECRET_ID=lma/release-validation/<x.y.z>/cognito-user \
  LMA_TEST_LARGE_EXPORT=1 LMA_TEST_PLAYBOOK_DEFAULT=1 LMA_TEST_VP_VIDEO_LAUNCH=1 \
  LMA_TEST_LIVE_MEETING_UI=1 \
  LMA_INTEG_EVENTS_CONTROL=1 \
  make integ-tests-nightly STACK=lma-rc-<xyz> INTEG_JUNIT=scratch/release-validation/integ-default.xml
```

`LMA_INTEG_EVENTS_CONTROL=1` makes `test_meeting_events.py` leave a standing control
rule on the stack's meeting event bus, with its target and an SQS queue; add them to
the state file when tier C starts, and remove them in teardown (below).
`make integ-tests-nightly` fails a skipped test (`--no-skips`), so a pass cannot hide
a lapsed credential. Each of the nightly's three shards takes about 28 minutes in CI,
so expect about an hour and a half for the whole set; `SHARD=1/3` to `3/3` split it, but
run the shards one after another on one stack, never at once (the nightly's own
`resource_group` exists because two runs on one stack race). Pass: exit 0. Record
passed, failed and skipped counts from the JUnit file, and compare the passed count
with `PREV`'s record: fewer tests than the previous release, with no test removed
on purpose, is a finding.

The latest nightly on `develop` (`nightly_integ_report` in GitLab) is supporting
evidence only: it tests `lma-integtest1`, not the candidate.

### D. Integration suite, every opt-in suite

Each opt-in suite below is gated on an `LMA_TEST_*` flag. Run them **one at a time**
on the candidate stack, after tier C: several change deployment-wide settings for
their run and put them back in teardown, and the deletion suites delete the
transcripts or recordings of **every** meeting that ends on the stack while they
run. Run them as `AWS_PROFILE=default LMA_TEST_USER_SECRET_ID=<secret> <FLAG>=1
.venv/bin/python -m pytest integ-tests/<file> --stack-name lma-rc-<xyz> -s`, or with
`make integ-tests STACK=lma-rc-<xyz> <FLAG>=1` for the whole suite plus that flag.
`integ-tests/README.md` describes each one (time, model calls, what it changes).

| Flag | Test file(s) | Needs |
|---|---|---|
| `LMA_TEST_CONSENT` | `test_meeting_consent.py`, `test_consent_evidence_verdicts.py` (and, with the live-meeting flags of tier E, `test_vp_consent_objection_leave.py`, `test_vp_spoken_consent.py`) | Pillow |
| `LMA_TEST_DESKTOP_VIDEO` | `test_desktop_video.py` | ffmpeg with libx264, `requirements-video.txt` |
| `LMA_TEST_BROWSER_VIDEO` | `test_browser_video.py` | about 8 minutes; changes recording and consent settings |
| `LMA_TEST_BROWSER_EXTENSION` | `test_browser_extension.py` (the extension the stack serves, in Chromium; `LMA_TEST_EXTENSION_BUILD` names a local build instead) | Playwright Chromium |
| `LMA_TEST_STREAM_PAGE_AUDIO` | `test_stream_page_audio.py` | Chromium and a display: prefix `xvfb-run -a` |
| `LMA_TEST_STREAM_PAGE_VIDEO` | `test_stream_page_video.py` | Chromium and a display: prefix `xvfb-run -a` |
| `LMA_TEST_RECORDING_PLAYBACK` | `test_recording_header.py` (the playback case) | Chromium |
| `LMA_TEST_GUIDANCE_CHECKS` | `test_guidance_checks.py` | about 10 minutes |
| `LMA_TEST_GUIDANCE_TIMING` | `test_guidance_timing.py` | about 4 minutes |
| `LMA_TEST_ASR_SESSIONS` | `test_asr_listening_session.py` | the ASR MicroVM stack; about 3 minutes of MicroVM time |
| `LMA_TEST_ASSISTANT_PROFILE` | `test_assistant_profile.py` | an installed, active MCP server for its per-server check |
| `LMA_TEST_ASSISTANT_SKILLS` | `test_assistant_skills.py` | |
| `LMA_TEST_HOSTING_ASSISTANT` | `test_hosting_presets.py` (the requester check) | |
| `LMA_TEST_MEETING_ARCHIVE` | `test_meeting_archive.py` | an assumed role (the instance role is one) |
| `LMA_TEST_MEETING_PACK` | `test_meeting_pack.py` | Chromium, Pillow |
| `LMA_TEST_MEETING_PAGE_ROLES` | `test_meeting_page_roles.py` | Chromium |
| `LMA_TEST_LAPTOP_LAYOUT` | `test_laptop_layout.py` | Chromium |
| `LMA_TEST_LIVE_PANEL` | `test_live_panel.py` | Chromium |
| `LMA_TEST_WHITEBOARD_LINKS` | `test_whiteboard_links.py` | Chromium |
| `LMA_TEST_TRANSCRIPT_DELETION` | `test_transcript_deletion.py` | **alone on the stack** |
| `LMA_TEST_RECORDING_DELETION` | `test_recording_deletion.py` | **alone on the stack**; ffmpeg |

Already on in tier C: `LMA_TEST_LARGE_EXPORT`, `LMA_TEST_PLAYBOOK_DEFAULT`,
`LMA_TEST_VP_VIDEO_LAUNCH` and `LMA_TEST_LIVE_MEETING_UI`. The other `LMA_TEST_*` variables are not suites but
inputs: credentials (`LMA_TEST_USERNAME`, `LMA_TEST_PASSWORD`,
`LMA_TEST_USER_SECRET_ID`), output directories (`LMA_TEST_MEETING_EXPORT_OUT`,
`LMA_TEST_MEETING_PACK_OUT`), knobs (`LMA_TEST_KEEP_MEETING`, `LMA_TEST_HEADED`,
`LMA_TEST_FFMPEG`, `LMA_TEST_WAV`, `LMA_TEST_STREAM_SECONDS`,
`LMA_TEST_EXTENSION_STREAM_SECONDS`, `LMA_TEST_EXTENSION_CONTINUE_SECONDS`,
`LMA_TEST_UPLOAD_FAILURE_TIMEOUT_S`, `LMA_TEST_PARTICIPANT_EMAIL`,
`LMA_TEST_REFRESH_CONFIG_READERS`), and the meeting inputs of tier E.

With a flag set, a missing dependency fails the run instead of skipping, which is
what makes a pass mean something. Pass per suite: exit 0. After a suite that was
killed, open the Configuration page's history on the candidate stack and put back any
setting its teardown did not restore before running the next one.

### E. Live meetings

These need a real meeting, so they need the owner or a stored meeting.

| Test | Command | Needs |
|---|---|---|
| VP alone in a real meeting: joins, `ACTIVE`, leaves when alone, ends from LMA | `LMA_TEST_VP_LIVE_MEETING=1 ... pytest integ-tests/test_vp_live_meeting.py` (and `test_meeting_preparation.py`'s live part) | a meeting open to guests with no host, in a Secrets Manager secret named by `LMA_TEST_LIVE_MEETING_SECRET_ID`, in the candidate's Region (`docs/scheduled-integration-tests.md`, "Optional: a Virtual Participant in a live meeting") |
| VP in Google Meet with a scripted guest speaking and chatting | `LMA_TEST_MEET_URL=<url> ... pytest integ-tests/test_meet_end_to_end.py` | an open-access Meet link that admits guests with nobody hosting |
| Spoken consent and objection-leave in a live meeting | `LMA_TEST_CONSENT=1 LMA_TEST_SPOKEN_CONSENT=1 LMA_TEST_MEET_URL=<url>` (`test_vp_spoken_consent.py`); `LMA_TEST_CONSENT=1 LMA_TEST_VP_LIVE_MEETING=1` (`test_vp_consent_objection_leave.py`) | as above |
| Start now of a scheduled VP | `LMA_TEST_VP_START_MEETING='<PLATFORM> <meeting id or URL>'` (`test_vp_launch_access.py`) | any meeting, an ended one will do |
| Real VP join, Zoom or another platform, with the whole suite | `make integ-tests-live STACK=lma-rc-<xyz> PLATFORM=ZOOM MEETING_ID=<id> MEETING_PASSWORD=<pw>` | **the owner hosting**: the meeting must be live |
| A meeting with people in it: Teams, Zoom, Chime, Webex as the owner chooses; voice assistant and avatar if enabled | the owner's manual pass, following `docs/dependency-upgrade-validation-runbook.md` Steps 2 and 3 for what to watch | **the owner** |

Ask the owner which of these they will host and when; run the unattended ones
(stored meeting, Meet URL) yourself. A platform not exercised is listed under
*What was not validated*, by name. A Meet guest that Google turns away makes the
test skip: report that as NOT RUN with the reason, never as a pass.

### F. In-place upgrade from `PREV`

Before `make release`, the public template of each Region still **is** `PREV`, so
the upgrade needs no build of the old release. Follow
[test-upgrade](../test-upgrade/SKILL.md) with:

1. FROM: `AWS_PROFILE=default .venv/bin/lma deploy --stack-name lma-upg-<xyz>
   --region us-east-1 --admin-email <owner email> --wait` (no `--from-code`, no
   `--template-url`: the published template). Check its `Description` names
   `v<PREV>`. Start this early; it needs no build. Once it is up, give it its own
   throwaway test user and secret exactly as for the candidate stack (**A test user
   for the suites**, with `lma-upg-<xyz>` and a secret such as
   `lma/release-validation/<x.y.z>/upgrade-user`); the user survives the update, so
   both runs below use it.
2. Baseline on FROM as test-upgrade section 4 says: the integration suite from a
   `PREV` checkout (`git worktree add ../lma-v<PREV> v<PREV>`, then `make setup-cli-dev`
   and `.venv/bin/pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt`
   in it), one streamed meeting, and the configuration a user changes (a profile edit,
   a chat button, an installed MCP server, a scheduled VP). Run the suite as
   `AWS_PROFILE=default AWS_DEFAULT_REGION=us-east-1 LMA_TEST_USER_SECRET_ID=<upgrade secret> LMA_TEST_LARGE_EXPORT=1 LMA_TEST_PLAYBOOK_DEFAULT=1 LMA_TEST_VP_VIDEO_LAUNCH=1 LMA_TEST_LIVE_MEETING_UI=1 make integ-tests-nightly STACK=lma-upg-<xyz>`
   (the four opt-ins the nightly sets: those tests skip without them, and
   `--no-skips` turns a skip into a failure),
   so a test that skips for a missing credential fails instead of passing quietly
   (`make integ-tests` does not pass `--no-skips`). If `PREV`'s Makefile has no
   `integ-tests-nightly` target, run `.venv/bin/python -m pytest integ-tests/
   --stack-name lma-upg-<xyz> -m "not live" --no-skips` with the same environment, or
   without `--no-skips` if its `conftest.py` predates the option, and count skips
   separately. Tests that fail on `PREV` because
   they exercise features it lacks are listed, not counted against the upgrade.
3. **Start the availability poll**, detached, before the update:

   ```bash
   URL=$(AWS_PROFILE=default aws cloudformation describe-stacks --region us-east-1 \
     --stack-name lma-upg-<xyz> \
     --query "Stacks[0].Outputs[?OutputKey=='ApplicationCloudfrontEndpoint'].OutputValue" --output text)
   setsid nohup bash -c "while true; do echo \"\$(date -u +%FT%TZ) \$(curl -s -o /dev/null \
     -w '%{http_code} %{time_total}' --max-time 10 $URL)\"; sleep 15; done" \
     > scratch/release-validation/upgrade-availability.log 2>&1 &
   ```

   It records the web UI's status every 15 seconds. Stop it (and record its PID in
   the state file) once the update has finished and the comparison is done.
4. TO: `AWS_PROFILE=default .venv/bin/lma deploy --stack-name lma-upg-<xyz>
   --region us-east-1 --template-url <candidate template URL> --wait`, passing `-p`
   only for what the release's migration notes require.
5. Compare as test-upgrade section 7 says: `UPDATE_COMPLETE`, `Description` now
   `v<x.y.z>`, the FROM meeting still listed and readable, the configuration still
   in force, the release's upgrade notes in `docs/stack-updates-and-upgrades.md`
   checked, and the same `make integ-tests-nightly` command, with the same secret,
   from the second candidate worktree (`../lma-rc-<x.y.z>-upg`).

Pass: `UPDATE_COMPLETE` with nothing lost or broken. Record the parameter diff
between the two templates, the final status, the comparison, and from the poll:
the first and last non-200 response, the longest run of them, and the total time
the web UI did not answer 200. Any non-200 during the update is a finding to
explain in the record, not a failure by itself (an update replaces the web UI's
objects); a non-200 after `UPDATE_COMPLETE` is a failure.

### G. Security

On the candidate stack, after tiers C and D (the live access tests shorten the web
UI app client's ID token lifetime for one sign-in, which would race a suite signing
in at the same moment):

```bash
AWS_PROFILE=default make security-results STACK=lma-rc-<xyz> REGION=us-east-1
```

That runs SRT, the static role checks, `make stacktest-rbac` and a passive
`make stacktest-zap`, writing `scratch/security-results/summary.md`. SRT's first
setup on a host (`make srt-setup`) asks for an AWS profile and cannot complete in a
Bash tool call, which has no TTY: if `.srt/srtconfig.json` is missing in the
candidate checkout, ask the owner to run `make srt-setup` there once in a terminal,
and never set `GITLAB_CI` or `GITHUB_ACTIONS` to get past it. Run
`make srt-clean-preview` first, and `make srt-clean` if build output is present, so
the scan matches CI's.

**Keep tier G's reports before anything overwrites them.** The reports live in the
checkout's `scratch/` and `.srt/`, and any later `make integ-tests` from the same
checkout (the default set includes the access tests) rewrites
`scratch/api-test-results/report.json`. Right after `make security-results`, copy
with `cp -p` (the curator reads the live tests' JUnit file only when it was written
within an hour of `report.json`, so keep the times) `.srt/issues.json`,
`scratch/security-results/static-roles.xml`, `scratch/security-results/live-rbac.xml`,
`scratch/api-test-results/report.json` and the passive scan's
`scratch/zap-reports/<run folder>/summary.json` (where `latest` points now) into
`scratch/release-validation/security/`.

Then the **active** ZAP scan, last, since it sends attack payloads and mutations as an
Admin. It runs only on the candidate stack, which this run created as a throwaway:
say so to the owner in the opening message, as
[run-security-tests](../run-security-tests/SKILL.md) requires a stack the owner has
accepted as throwaway, and skip it (NOT RUN, with the reason) if they object.

```bash
AWS_PROFILE=default make stacktest-zap STACK=lma-rc-<xyz> REGION=us-east-1 ZAP_ACTIVE=1
```

Pass: SRT 0 open High or Critical (or each triaged per
[srt-security-scan](../srt-security-scan/SKILL.md)); static and live access checks 0
failed and 0 not run except where the reason is recorded; ZAP no `FAIL` rule. Report
counts only (passed, failed, not run, alerts by risk), per
[run-security-tests](../run-security-tests/SKILL.md), "Where results go". Compare
every count with `security/test-results/<PREV>/summary.json`; **movement in either
direction is a finding** to explain. If `PREV` has no snapshot, say so in the record:
this run's counts are the baseline for the next one, and nothing is compared.

### H. AWS Continuum penetration test (only with the owner's yes)

If the owner said yes, this is the **first** thing started after the build, because
it is the longest pole. Follow [run-security-tests](../run-security-tests/SKILL.md),
"The AWS Continuum penetration test", and `docs/security-testing.md`. It deploys its
own disposable stack, so it neither needs nor disturbs the candidate stack.

```bash
# The plan, no AWS call: show it to the owner.
AWS_PROFILE=default make stacktest-continuum MAX_TASK_HOURS=20 \
  TEMPLATE_URL=<candidate template URL> DRY_RUN=1
# The billed run, detached, only after the owner approved this run and its cap here:
AWS_PROFILE=default make stacktest-continuum MAX_TASK_HOURS=20 \
  TEMPLATE_URL=<candidate template URL> RUN_ID=<id> CONFIRM=1
```

`TEMPLATE_URL=` deploys the candidate build, so the pentest sees the same artifacts as
every other tier; `FROM_CODE=1` builds the checkout again instead, and then has to
be staggered with any other build (binfmt). `ADMIN_EMAIL`, if passed, must be an
`@example.com` address. After an interrupted run, `ACTION=teardown RUN_ID=<id>`;
the same `RUN_ID` resumes a run. Pass: exit 0, meaning the job completed and was
exported; it is not a statement about the findings. Record the job status, whether
`MAX_TASK_HOURS` ended it (then coverage was cut off by the cap; say so), and counts
by risk level and validation status. The export under `scratch/continuum/<run id>/`
is finding detail: it never goes into the record's public parts, a commit, a pull
request or an issue. Confirmed findings are triaged and fixed through neutral pull
requests; `dispositions.json` is written once the fixes have merged, which is what
tier I needs. Those fixes merge to `develop`; bring them onto `release/<x.y.z>`
through a pull request to the release branch that cherry-picks only the fix commits
(merging `develop` would bring in everything merged since the cut, which the owner
would have to accept as part of the release). Move each fix's CHANGELOG entry from
`## [Unreleased]` into the `## [<x.y.z>]` section and leave `[Unreleased]` empty, as
`make release` requires. When the release pull request later merges into `develop`,
those entries are still under `develop`'s `[Unreleased]` from the fix pull requests:
remove them there in the merge resolution, so each appears once, in `[<x.y.z>]`
(`make release DRY_RUN=1` refuses a non-empty `[Unreleased]`, which catches a miss).
That makes a new candidate commit. Move both candidate worktrees to it
(`git -C ../lma-rc-<x.y.z> checkout --detach <new sha>`, the same for
`../lma-rc-<x.y.z>-upg`), re-run `make setup-cli-dev` in each, and rebuild with
**Build once, deploy three times** under a fresh artifact prefix (for example
`lma-rc-<x.y.z>-2`; never the old one), then update the candidate stack to the new
template and re-run the tiers the fix can affect (at least tier G, and C if it
changed deployed code), recording the commit each tier ran at. Re-read tier A's CI
evidence for the new SHA. Tier F's result stands for the earlier commit; re-run it
when the fix changed a template, and otherwise say in the record which commit it
tested. Tier I's snapshot is
then written from the new commit, so Step 8's push stays a fast-forward.

### I. Security snapshot

Follow [curate-security-results](../curate-security-results/SKILL.md). From tier G's
copied reports (passive ZAP, not the active scan), plus tier H's triaged export when
it ran:

```bash
D=scratch/release-validation/security
make security-snapshot CONTINUUM_DIR=scratch/continuum/<run id> CONTINUUM_TASK_HOURS_USED=<hours> \
  CURATE_ARGS="--stack-version <x.y.z> --srt-issues $D/issues.json --static-junit $D/static-roles.xml \
  --access-report $D/report.json --access-junit $D/live-rbac.xml --zap-summary $D/summary.json \
  --commit srt=<sha> --commit static-roles=<sha> --commit live-rbac=<sha> --commit zap=<sha>"
```

Without tier H, drop the two `CONTINUUM_*` variables: `continuum.md` then records the
test as not run, and the release pull request says why. Alternatively re-run tier G
with `SNAPSHOT=1` (and `CONTINUUM_DIR=` once tier H is triaged), which stamps the
commits itself. Read
`summary.md`, `summary.json` and `continuum.md` line by line before committing
`security/test-results/<x.y.z>/` on the release branch; it is the only output of this
skill that is published. This tier writes and reviews the snapshot but does not
commit it: prep Step 8 does, in the candidate worktree where the snapshot was written
(it is detached at the candidate commit, so Step 8's push is
`git push github HEAD:release/<x.y.z>`, a fast-forward), after asking as Step 8 says.

### J. ASR engine

Always, on the candidate stack, the shipped bundle (`defaultBundleId` in
`lma-asr-microvm-stack/source/catalog.json`) against Amazon Transcribe on a clean
packaged meeting. The stack already runs that bundle, so nothing is switched:

```bash
AWS_PROFILE=default make asr-benchmark STACK=lma-rc-<xyz> DATASET=ami/IS1009c \
  BUNDLES=<defaultBundleId> TRANSCRIBE=1 DRY_RUN=1      # then without DRY_RUN, detached
```

When this release changed the ASR engine (anything under `lma-asr-microvm-stack/`,
the transcriber's MicroVM path, or `catalog.json`), compare every bundle the release
ships as [asr-benchmark](../asr-benchmark/SKILL.md) describes; each switch updates the
stack, so run it after every other tier on that stack. Record WER per channel,
speakers found, and cost per audio hour for each engine, against `PREV`'s record.
A WER or cost rise is a finding. Do not run meetings on the stack during the
benchmark.

### K. Load

There is no make target or pass threshold for load. From the candidate checkout,
with the load simulator installed as `utilities/load-simulator/README.md` says
(into the candidate checkout's venv:
`.venv/bin/pip install -e 'utilities/load-simulator[websocket]'`, and run it as
`.venv/bin/lma-load`):

```bash
export LMA_STACK_NAME=lma-rc-<xyz> AWS_DEFAULT_REGION=us-east-1 AWS_PROFILE=default
.venv/bin/lma-load stack-info
.venv/bin/lma-load concurrent --driver kinesis --meetings 10 --duration 2m
.venv/bin/lma-load concurrent --driver websocket --meetings 10 --duration 5m \
  --email-prefix <prefix> --email-domain <domain>
.venv/bin/lma-load cleanup --target-run-id <run id it printed>
```

The websocket driver needs both `--email-prefix` and `--email-domain`: its synthetic
users are `<prefix>+loadtest-<run id>-NNNN@<domain>`, so point them at an inbox the
owner controls, or at a domain that delivers nowhere if the stack allows any domain
(`AllowedSignUpEmailDomain` restricts it). Record what it reports (meetings started and completed, errors, latencies) against
`PREV`'s record. Without a recorded threshold, a pass is "no errors, every meeting
completed"; say that this is the criterion.

### L. Clients

Automated: the Windows and macOS build and self-test jobs of the candidate's CI run
(tier A), the browser extension's Playwright smoke test in the same run, and in
tier D `LMA_TEST_BROWSER_EXTENSION`, `LMA_TEST_BROWSER_VIDEO` and
`LMA_TEST_DESKTOP_VIDEO` (the desktop app's stream, simulated). What only the owner
can do: install the extension from the candidate stack's download and record a real
meeting tab; install the Windows and macOS apps (CI's artifacts, or the stack's
download) and record a meeting with a microphone, with screen video and with the
meeting consent step. Ask the owner for that pass, list what they checked, and put
any client not checked under *What was not validated*.

### M. Post-publish check (after `make release`)

The release skill's step 5. On a new throwaway stack, or the upgrade stack if it was
kept for this:

1. The published `lma-main.yaml` of each release Region (the table in
   `docs/stack-updates-and-upgrades.md`, "Template URLs by Region") has a
   `Description` naming `v<x.y.z>`: `curl -s <url> | grep -m1 Description`.
2. Deploy or update a stack from the published template of `us-east-1`
   (`lma deploy` with no template option), then `make integ-tests STACK=<stack>`. A
   new stack takes `-p EnableDataRetentionOnDelete=false`, as the candidate stack
   does, so its deletion leaves nothing behind.
3. `gh release view v<x.y.z> -R aws-samples/amazon-transcribe-live-meeting-assistant --json assets`
   lists the solution profile's tarball, `.sha256` and `.build.json`.

## Teardown

Work from the state file. Delete only what this run created; anything else, ask.

- The meeting events control rule, its target and its queue, before the candidate
  stack is deleted (`docs/scheduled-integration-tests.md`, "The suite itself"):
  `AWS_PROFILE=default AWS_DEFAULT_REGION=us-east-1 .venv/bin/python integ-tests/meeting_events_probe.py lma-rc-<xyz> --remove-control`.
  Do the same for the upgrade stack if its runs set the flag.
- Stacks: `AWS_PROFILE=default .venv/bin/lma delete --stack-name <stack> --region us-east-1 --yes`
  for the candidate stack, and the upgrade stack unless it is kept for tier M, now,
  and the post-publish stack (or the kept upgrade stack) once tier M is
  done (step 12 of **Order of the run**). The upgrade stack was created
  with the default `EnableDataRetentionOnDelete=true`, so its tables, buckets, user
  pool and KMS key remain: remove them as `docs/cleanup.md` describes. The same holds
  for tier M's stack when it is the kept upgrade stack, or a new stack deployed
  without `-p EnableDataRetentionOnDelete=false`.
- Continuum: confirm its own teardown left nothing (run-security-tests lists what to
  check); the agent space, which holds the findings, is kept unless
  `KEEP_AGENT_SPACE=0` was passed; ask the owner whether to keep it.
- Every test user (each one's printed teardown command) and every secret the run
  created, for the candidate and the upgrade stacks (the upgrade stack's once tier M
  is done, when that stack is kept for it).
- The candidate build's artifacts: the `lma-rc-<x.y.z>/` prefix in the artifact bucket
  the publish log named, and any rebuild prefix the state file lists.
- The availability poll and any other background process still running.
- The worktrees (`git worktree remove`: the candidate's two and the `PREV` one) and
  their venvs, scratch venvs: only after prep Step 8 has committed and pushed the
  snapshot from the candidate worktree (step 10 of **Order of the run**).

Report what was deleted, and anything left up with the reason.

## Operating a multi-hour run — what goes wrong

1. **Run long commands detached and poll them.** `setsid nohup <command> >
   scratch/release-validation/<tier>.log 2>&1 &`, with `PYTHONUNBUFFERED=1` for
   Python drivers, so a session that ends does not kill a deploy halfway. Track
   stacks from CloudFormation (`describe-stacks`, `describe-stack-events`), not from
   the log alone. Do not wait on `pgrep -f <command>` in a loop: it matches the loop
   itself and never ends; wait on a PID or a file.
2. **Assume the host restarts.** Keep the state file current (stacks, run ids,
   PIDs, which tier finished at which commit), so a restarted session can tell a
   killed run from a slow one and resume: the Continuum driver resumes from the same
   `RUN_ID`; a killed suite is re-run whole.
3. **One build at a time.** Two builds on one host collide on QEMU binfmt
   registration, even from different checkouts. Overlapping CloudFormation phases is
   fine.
4. **A deploy that exits 0 may have done nothing.** Untracked files in the bundle
   make the build refuse and exit 0. After every deploy, check `LastUpdatedTime`
   moved and the `Description` names the expected version.
5. **One writer per stack.** Never run two suites, a suite and the access tests, or
   anything with the ASR benchmark, at the same time on one stack. The opt-in suites
   change deployment-wide settings and the deletion suites delete other meetings'
   data.
6. **Record the commit, not "the tree".** Several sessions may share a checkout;
   work in the run's own worktree and record `git rev-parse HEAD` beside each result.
7. **A pass that skipped is not a pass.** Count skips separately; any skip in a run
   that should have none (`--no-skips`, or a flag set) is investigated before the row
   is written.
8. **Watch the disk.** `/tmp` runs out of inodes from venvs (`df -i /tmp`); keep venvs
   and worktrees on real disk and remove them when their tier is done.

## The validation record

There is no committed record for LMA releases. Write it to
`scratch/release-validation/<x.y.z>.md` in the main checkout (not a worktree that will
be removed). `scratch/` is ignored by git, and the record names stacks and can hold
findings, so it is never committed, attached or pasted into a pull request. The only
published output of a validation is the counts-only
`security/test-results/<x.y.z>/`; the release pull request may say, at summary level,
which tiers ran and which did not, with no finding in it.

```markdown
# LMA <x.y.z> release validation

Candidate commit <sha> on release/<x.y.z>; validated <date range>; Region us-east-1.
Stacks: <names, parameters>. Previous release: <PREV>. Continuum: <yes/no, asked when, by whom>.

## Verdict
<one paragraph: ready to release or not, and why>

## Results
| Tier | Result | Counts | Compared with <PREV> | Commit | Notes |
|---|---|---|---|---|---|
| A Offline gates | PASS / FAIL / NOT RUN | ... | ... | ... | ... |
| ... one row for every tier A to M, and Teardown ... |

## Findings
<ordered by how much they matter; product findings and test or tooling findings
separately; each with what was measured, what is inferred, what is unverified.
Security findings: counts here, detail only in the owner's private notes>

## Not run, and why
## What was not validated
<platforms, clients, Regions, configurations nobody exercised>

## Reproduce
<the commands as run, with stack names>
```

What counts as a **finding**: any failed check; any skip where none was expected; any
security count that moved from `PREV`, in either direction; fewer integration tests
than `PREV` without a deliberate removal; an upgrade that lost data or configuration,
or a web UI outage after `UPDATE_COMPLETE`; a coverage component below its floor; a
WER or cost rise in tier J; load errors; a pass that never reached the code under
test. Improvements are worth a line too.

**Comparing with `PREV`.** `security/test-results/<PREV>/summary.json` holds the
previous security counts. The previous record, if one was kept, is
`scratch/release-validation/<PREV>.md` in the same checkout; if none exists, say so
and treat this record as the baseline for the next one.

## Reporting

The owner may read only the final message. In prose: what was validated (version,
commit, stacks, Region), how long it took and what it cost where known, what is
still up; then the per-tier table (tier, result, counts, against `PREV`); then every
failure, NOT RUN, vacuous pass and moved security count written out in full, with
what was measured and what is not known; then test or tooling findings separately;
then where the record and the snapshot are. Security results as counts only.
