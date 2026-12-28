---
title: "Release Runbook"
deployment: [cloud]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Release Runbook

This page is for maintainers. It describes how a version of LMA is released: what a
release consists of, the order of the steps, and how to recover when one fails.
Two skills drive it: `.claude/skills/prep-develop-for-release/SKILL.md` prepares
`develop`, and `.claude/skills/release/SKILL.md` runs `make release`, which does the
mechanical steps below in a fixed order and checks each step's preconditions before
it changes anything. `scripts/release.py` is the authority for the exact checks.
Between the two, `.claude/skills/release-validation/SKILL.md` runs every test tier
against the release candidate and keeps a local validation record.

## What a release is

A release `x.y.z` is:

- a commit on `develop` where `VERSION` is `x.y.z` (stamped by `make version`, which
  also writes the SDK and CLI package versions and the solution profile manifest),
  `CHANGELOG.md` has a `## [x.y.z] - <date>` section under an empty
  `## [Unreleased]`, and the solution profile has been reviewed for the release;
- that commit merged into `main` as `Merge branch 'develop' vx.y.z`, tagged `vx.y.z`,
  and pushed with the tag to both remotes (`github`, the public repository, and
  `origin`, its GitLab mirror);
- the templates and artifacts published, publicly readable, to every Region
  `aws-release.sh` lists, by `publish.sh` and `lma publish`;
- a GitHub Release `vx.y.z` whose notes are the CHANGELOG section, with the solution
  profile tarball attached by `.github/workflows/solution-profile-release.yml`;
- the documentation site deployed to GitHub Pages from the tag (`make docs-deploy`);
- `develop` moved on to `x.y.(z+1).dev1` with `make version`.

### What lands in each bucket

Each line of `aws-release.sh` publishes to the bucket `<basename>-<region>` under the
prefix `<prefix>`:

| Key | Written | What reads it |
|---|---|---|
| `<prefix>/lma-main.yaml` | Overwritten by every release | The Launch Stack buttons in `README.md` and [Prerequisites & Deployment](prerequisites-and-deployment.md), the template URLs in [Stack Updates & Upgrades](stack-updates-and-upgrades.md), and `TEMPLATE_URLS` in `lib/lma_cli_pkg/lma_cli/commands/stack.py`, which `lma deploy` uses |
| `<prefix>/<x.y.z>/...` | Once per version | The nested templates and artifacts `lma-main.yaml` names; a later release writes a new version's prefix beside it |

The floating `lma-main.yaml` is the only key a release overwrites, so it is the only
thing that changes for someone who deploys from the published template. Its
`Description` names the version (`LMA (vx.y.z)`), and every nested `TemplateURL` in
it points under `<prefix>/<x.y.z>/`. The verification step checks both.

## 1. Preconditions

- `develop` is prepared and pushed, as the prep-develop-for-release skill leaves it,
  and is identical locally and on both remotes; so is `main`, and `main` is an
  ancestor of `develop` (a commit made on `main` alone, such as a documentation fix
  after the previous release, must be merged into `develop` first).
- The `lma` CLI is installed from this checkout at this version (`make setup`).
  `make release` checks that `lma --version` reports `VERSION` and that the SDK and
  CLI it imports are this checkout's.
- Docker with the buildx plugin, SAM CLI, Node.js and the AWS CLI are installed, as
  `lma publish` needs (`lma check-prereqs`). The publish builds the container images
  and reuses them from `.lma-publish/images/` for every later Region (unless a base
  image tag moves between two Regions' publishes, which rebuilds it for the later
  ones). Each image's
  cache key holds the current digest of every base image its Dockerfile names, so the
  first Region's publish rebuilds an image whose base image has been patched since the
  last publish, with no `--force` and no need to delete the directory. A base image
  whose tag still names the same digest is not rebuilt, so packages a Dockerfile's
  `RUN` steps install from Debian, npm or PyPI stay at what the cached build installed;
  to refresh those as well, delete `.lma-publish/images/` before the first Region's
  publish (see [Deployment Artifacts](deployment-artifacts.md)).
- The shell holds temporary credentials for the publishing account. Environment
  variable credentials take precedence over `AWS_PROFILE`. The repository is public:
  never write the account id into a tracked file. `make release` refuses to publish
  when the account id appears in one, and checks the account strictly when
  `RELEASE_ACCOUNT_ID` is set in the environment. The confirmation prompt names the
  account; without `RELEASE_ACCOUNT_ID`, a publishing step shows it at a terminal
  even with `CONFIRM=<x.y.z>`, and refuses `CONFIRM=` where there is no terminal.
- `make release` runs on `develop`; a real run stops on any other branch.
- `gh` is signed in with access to the public repository.
- A release that needs an action from people who upgrade (the first release without
  AppSync does: upgrade with no meetings in progress, download the browser extension
  and the Desktop Capture App again, move AppSync callers to the REST API, delete the
  old GraphQL API log group) has its steps both in its CHANGELOG entries, which become
  the GitHub Release's notes, and in the release's section of
  [Version Migration Notes](stack-updates-and-upgrades.md#version-migration-notes).
  When the version is stamped, give that section the version's own heading (for
  example, "Upgrading from 0.4.x" becomes `v<x.y.z>`, and point the links
  to `#upgrading-from-04x` at the new anchor).

## 2. Ordered steps

`make release CONFIRM=<x.y.z>` runs every step in this order after running all of
their checks; `make release DRY_RUN=1` prints the plan and runs only the read-only
checks. Each phase can be run alone with `PHASE=`, which is how a stopped release is
resumed.

### Step 1 — Merge, tag and push (`PHASE=git`)

The preflight requires `VERSION` final, a clean tree, `develop` and `main` in sync
on both remotes, `main` an ancestor of `develop`, no `v<x.y.z>` tag or GitHub
Release yet, the CHANGELOG section with an empty `[Unreleased]`, and
`make solution-profile-check` passing. Then `develop` is merged into `main` with
`--no-ff`, tagged, and `main` and the tag are pushed to both remotes.

### Step 2 — Draft the GitHub Release (`PHASE=publish`)

With HEAD at the tag, the tree clean, and `gh` able to read the repository, the
GitHub Release is created as a draft titled `v<x.y.z>`, with the CHANGELOG section
as its notes, before anything is published; a rerun reuses the draft.
Repository-relative links are pointed at the tag. GitHub accepts at most 125,000
characters in a release body; a longer section is cut at the last whole entry that
fits, with a line at the top linking `CHANGELOG.md` at the tag for the rest.

### Step 3 — Publish the templates

`aws-release.sh` runs each Region's
`./publish.sh <basename> <prefix> <region> public` in turn and stops at the first
failure (`set -e`). Its output goes to `scratch/release-<x.y.z>-publish.log`;
`make release` prints each Region's start and finish, a heartbeat every minute and
a warning after five minutes without output. Interrupting `make release` stops the
publisher as well.

### Step 4 — Verify without credentials

For every Region, `lma-main.yaml` must be readable anonymously, its `Description`
must name `v<x.y.z>`, and every nested `TemplateURL` in it must be under
`<prefix>/<x.y.z>/` and readable anonymously.

### Step 5 — Publish the GitHub Release

Only after every check passes is the draft published and marked latest. Publishing
it starts the solution profile workflow, which attaches the profile tarball, its
`.sha256` and its `.build.json`.

### Step 6 — Deploy the documentation site (`PHASE=post`)

`make docs-deploy` from the tag. Its build adds missing front matter and sidebar
entries in place; `make release` reports any file it changed, and puts the tag's
copy back so the change does not ride along onto `develop`. Fix those on `develop`.

### Step 7 — Start the next cycle on develop

`develop` takes any commits merged while the release ran and then `main`'s merge
commit, `make version V=<x.y.(z+1)>.dev1` stamps the next development version, and
`make solution-profile-check` must pass before the commit
`chore(version): bump version to <next>` is pushed to both remotes. Only the files
`make version` writes are committed.

## 3. Failure and recovery

Every stop prints `STOPPED:` with its reason, and nothing after the failing step has
run.

- **A preflight check fails.** Nothing was changed. Fix the cause and rerun.
- **A push in `PHASE=git` fails** after the merge and tag were made locally (for
  example `origin` accepted `main` and `github` refused it). Rerunning `PHASE=git`
  stops because the tag exists, and `PHASE=publish` stops because the tag is not on
  every remote. Fix the cause, push what is missing by hand
  (`ALLOW_SHARED_BRANCH=1 git push <remote> main` and `git push <remote> v<x.y.z>` for
  each remote that lacks them; never force), check `git ls-remote --tags <remote>`
  on both, then run `PHASE=publish`.
- **`aws-release.sh` fails.** The GitHub Release stays a draft. Read the end of the
  log, fix the cause and rerun `PHASE=publish`; it republishes every Region, which
  writes the same keys again, and reuses the draft.
- **Verification fails.** The release stays a draft. Do not publish it by hand;
  find why the Region's template is missing, private or at another version, and
  rerun `PHASE=publish`.
- **The docs deploy or the bump fails.** The release is already out. Rerun
  `PHASE=post`, with `SKIP_DOCS=1` if the docs were deployed or `SKIP_BUMP=1` if
  `develop` was bumped; it asks for the version (or `CONFIRM=`) first, and takes the
  version from `main`, so it can be rerun from `develop` after a failed bump (first
  `git checkout -- .` if the bump stopped before its commit). A failed
  docs deploy puts back the files the docs build changed, so the rerun starts from a
  clean tree. The same two flags also apply to the post steps of
  `PHASE=publish` and of a whole run.
- **A published template turns out to be broken.** The previous version's
  artifacts are still in place under their own prefix, so publishing the previous
  tag again (check it out and run `aws-release.sh`) points `lma-main.yaml` back at
  them. A tag from before `make release` existed has an `aws-release.sh` that also
  deploys that tag's documentation site; run `make docs-deploy` from the current
  release afterwards to put the site back. Then fix forward with a new patch release. Do not move or delete a pushed
  tag, and do not force-push `main` or `develop`.

## 4. What is not automated

- Preparing `develop`: the CHANGELOG prune and cut, the solution profile review and
  the security test snapshot (the prep-develop-for-release skill).
- Getting the publishing account's credentials into the shell.
- Testing the published release on a live stack: deploy or update a non-production
  stack from the published template and run the integration tests
  (`.claude/skills/integ-tests/SKILL.md`).

## 5. Post-release checklist

- `gh release view v<x.y.z>` shows a published release with the solution profile's
  three files attached.
- The Launch Stack buttons open a template whose description names `v<x.y.z>`.
- The documentation site shows the release's pages; new pages return 404 until the
  GitHub Pages build that `docs-deploy` starts has finished.
- `develop` is at `<x.y.(z+1)>.dev1` on both remotes and its `Lint and unit tests`
  run passes.
