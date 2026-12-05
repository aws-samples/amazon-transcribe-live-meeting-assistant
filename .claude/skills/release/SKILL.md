---
name: release
description: "Use for 'release <x.y.z>' or 'ship the release' after prep-develop-for-release: merge develop to main, tag, publish the templates to every release Region, create the GitHub Release, deploy the docs and start the next cycle on develop, with make release."
---

# Release — LMA

Use this skill once [prep-develop-for-release](../prep-develop-for-release/SKILL.md)
has been done, its pull request merged, and `develop` is identical on both remotes.
It drives `scripts/release.py` (`make release`), which does the mechanical steps of
[docs/release-runbook.md](../../../docs/release-runbook.md) in a fixed order and
checks each step's preconditions first. The script is the authority. This file says
when to run each phase and what to tell the user.

Trigger phrases: "release 0.4.2", "ship the release", "do the release now".

Never run a release, a phase of one, or `aws-release.sh` unless the user asked for
the release in this conversation. A dry run is always safe.

## What `make release` does

Run it from a terminal that already holds the publishing account's temporary
credentials, in the main checkout (its `.venv` holds the `lma` CLI the publish
uses). This is the one place where `AWS_PROFILE=default` (CLAUDE.md) is not used:
the credentials are the owner's, for the publishing account, and environment
variable credentials take precedence over `AWS_PROFILE`.
`make release CONFIRM=<x.y.z>` (phase `all`, the default) runs every check before it
changes anything, including `aws sts get-caller-identity`, so wrong or expired
credentials stop the release before the merge. It then asks once, naming the
version, the account and the role, and runs the phases below in order. Each phase can
also be run on its own with `PHASE=`, which is how a stopped release is resumed.

| Phase | Command | Steps |
|---|---|---|
| `git` | `make release PHASE=git` | Preflight: `VERSION` final, tree clean, `develop` and `main` identical locally and on `origin` (GitLab) and `github`, `main` an ancestor of `develop`, no `v<x.y.z>` tag or GitHub Release yet, a `## [<x.y.z>] - <date>` CHANGELOG section with an empty `[Unreleased]` above it, `aws-release.sh` well formed, and `make solution-profile-check` passing. Then it merges `develop` into `main` with `--no-ff` and the message `Merge branch 'develop' v<x.y.z>`, tags `v<x.y.z>`, and pushes `main` and the tag to both remotes |
| `publish` | `make release PHASE=publish` | Preflight: HEAD is the tag on both remotes, tree clean, the `lma` CLI reports `<x.y.z>` and imports this checkout's SDK and CLI, and the account and role of the credentials, which the confirmation names; the account id must appear in no tracked file, and with `RELEASE_ACCOUNT_ID` set a different account is refused; and `gh` can read the repository. Then it creates the GitHub Release as a **draft** titled `v<x.y.z>`, with the CHANGELOG section as the notes (reusing an existing draft), so a `gh` failure stops the release before anything is published. Then it runs `aws-release.sh` (log in `scratch/release-<x.y.z>-publish.log`), printing each Region's start and finish with its duration, a heartbeat every minute with the publisher's latest status line, and a warning after five minutes with no output; an interrupt stops the publisher too. It then verifies, without credentials, that every Region's `lma-main.yaml` names `v<x.y.z>` in its `Description` and that every nested template it names is under `<prefix>/<x.y.z>/` and public, and only then publishes the release as latest. After that it runs phase `post`, passing on `SKIP_DOCS=1` and `SKIP_BUMP=1` |
| `post` | `make release PHASE=post` | `make docs-deploy` from the tag, restoring and reporting any file the docs build changed in place. Then it switches to `develop`, takes any commits merged meanwhile and `main`'s merge commit, runs `make version V=<x.y.z+1>.dev1` and `make solution-profile-check`, commits only the files `make version` stamps as `chore(version): bump version to <x.y.z+1>.dev1`, and pushes `develop` to both remotes. `SKIP_DOCS=1` or `SKIP_BUMP=1` leaves out one half, in this phase or in the phases that end with it. Run on its own, it asks for the version (or `CONFIRM=`) first, naming what it will deploy and push |

`DRY_RUN=1` prints every command and runs only the read-only checks; a dirty tree,
a missing tag or an `lma` CLI at another version are reported as warnings instead of
stopping. On a development `VERSION` it stops at once with `STOPPED: VERSION is
'<x.y.z>.devN', not a final X.Y.Z`, which is expected between releases. Run it on
`develop`: on any other branch a real run stops, because the checks read the working
tree and the merge takes `develop`.

The confirmation prompt names the version, the account and the role. Without
`RELEASE_ACCOUNT_ID`, a step that publishes always shows that prompt at a terminal,
even with `CONFIRM=`, and refuses `CONFIRM=` where there is no terminal (the Bash tool
and `!` commands have none), because nobody would see the account. With
`RELEASE_ACCOUNT_ID` set, `CONFIRM=<x.y.z>` stands in for the prompt.

The release notes are the CHANGELOG section with its repository-relative links
pointed at the tag. GitHub accepts at most 125,000 characters in a release body; a
longer section (0.4.1's was about 188,000) is cut at the last whole entry that fits,
with a line at the top linking `CHANGELOG.md` at the tag. The preflight says so when
it applies.

Publishing 0.4.1 by hand took about 20 minutes for the four Regions (from the
session log; `make release` has not timed one yet). Each Region builds again,
because the publisher's change detection is per bucket and Region. Temporary
credentials can expire during a long run; start with a fresh session.

## Procedure

1. **Dry run.** `make release DRY_RUN=1`. Report any `STOPPED:` line and stop there.
   A `main has commits develop lacks` stop means a commit was made on `main` alone
   after the previous release; merge `main` into `develop` through a pull request
   first.
2. **Credentials.** Each `!` command and each Bash tool call starts a new shell, so
   exported credentials do not carry over. Recommend the user runs the release in
   their own terminal: paste the credentials, run `make release` on `develop`, and
   type the version at the prompt once it names the publishing account. To
   run it from the session instead, ask them to write the export lines to
   `scratch/release-creds.env` from a terminal (`umask 077; cat > scratch/release-creds.env`),
   run `source scratch/release-creds.env; rm -f scratch/release-creds.env; make release DRY_RUN=1`
   and show the user the account and role it prints. Once they confirm that is the
   publishing account, have them write the file again and run
   `source scratch/release-creds.env; rm -f scratch/release-creds.env; RELEASE_ACCOUNT_ID=<the id they confirmed> make release CONFIRM=<x.y.z>`
   in the background. The file is deleted as soon as it has been read, whether or not
   `source` succeeded. Without a terminal, `make release` refuses `CONFIRM=` for a
   publishing step unless `RELEASE_ACCOUNT_ID` is set, because nobody saw the prompt
   that names the account. `scratch/` is ignored by git. Never
   ask for credentials in the chat, and never write the account id into a tracked
   file, a commit message, a PR or the release notes: the repository is public.
3. **Check the account.** At a terminal, the confirmation prompt names the account
   and role; the user types the version only if it is the publishing account. From
   the session, the dry run in step 2 shows it, and `RELEASE_ACCOUNT_ID` makes the real
   run refuse any other account. Stop if it is not the publishing account.
4. **Report.** Give the release URL (`gh release view v<x.y.z> -R aws-samples/amazon-transcribe-live-meeting-assistant --json url`),
   the per-Region durations and verification results, whether the notes were cut,
   any file the docs build changed, the docs deploy result, and the new `develop`
   version and commit. Check that the *Solution profile release asset* workflow
   succeeded (`gh run list -R aws-samples/amazon-transcribe-live-meeting-assistant --workflow solution-profile-release.yml --limit 1`)
   and that the release carries its tarball, `.sha256` and `.build.json`. New docs
   pages return 404 until the GitHub Pages build that `docs-deploy` starts has
   finished, a few minutes later.
5. **Hand over** what this skill does not do: a live check of the published release
   on a non-production stack deployed or updated from the published template, with
   the integration tests ([integ-tests](../integ-tests/SKILL.md)), and the security
   test snapshot if the preparation recorded none
   ([curate-security-results](../curate-security-results/SKILL.md)). The live check
   is tier M of [release-validation](../release-validation/SKILL.md); the snapshot is
   its tier I, which normally ran on the release candidate before this skill, with
   every other test tier.

## When a phase stops

Every stop prints `STOPPED:` with the reason, and nothing after the failing step has
run.

- **A preflight check fails.** Nothing was changed. Fix the cause and rerun the phase.
- **A push in `PHASE=git` fails** after the merge and tag were made locally (for
  example `origin` accepted `main` and `github` refused it). Rerunning `PHASE=git`
  stops because the tag exists, and `PHASE=publish` stops because the tag is not on
  every remote. Fix the cause, push what is missing by hand
  (`ALLOW_SHARED_BRANCH=1 git push <remote> main` and `git push <remote> v<x.y.z>` for
  each remote that lacks them; never force), check `git ls-remote --tags <remote>`
  on both, then run `PHASE=publish`.
- **`aws-release.sh` fails.** The GitHub Release stays a draft. Read the log's last
  lines, fix the cause, and rerun `PHASE=publish`: it reuses the draft and
  republishes every Region, which writes the same keys again.
- **Verification fails.** The release stays a draft. Report each failing Region. Do
  not publish the release by hand until every check passes.
- **`docs-deploy` or the `develop` bump fails.** The release is already out. Rerun
  `PHASE=post`, with `SKIP_DOCS=1` if the docs were deployed. It takes the version
  from `main`, so it works from `develop`; if the bump stopped before its commit,
  `git checkout -- .` first undoes `make version`'s edits.

Do not delete or move a pushed tag, and do not force-push `main` or `develop`. If a
published template turns out to be broken, follow "Failure and recovery" in the
runbook.
