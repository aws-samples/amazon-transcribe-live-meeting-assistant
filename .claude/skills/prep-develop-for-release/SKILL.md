---
name: prep-develop-for-release
description: "Use for 'prep develop for release <x.y.z>' or 'prepare the release': stamp the version, prune and cut the CHANGELOG section, review the solution profile, record the security test snapshot and open the release pull request, so develop is ready for make release."
---

# Prep develop for a release — LMA

Use this skill to take `develop` from a development build to a commit that is ready
to merge to `main`, tag and publish with the [release](../release/SKILL.md) skill. It
stops before publishing: nothing here uploads, tags, creates a GitHub Release or
touches `main`. [docs/release-runbook.md](../../../docs/release-runbook.md)
describes the whole release.

Trigger phrases: "prep develop for release", "prepare the 0.4.2 release", "get
develop ready to release".

Two existing skills stay the authority for their steps; read each when you reach it
and follow it in full:

- [prepare-changelog](../prepare-changelog/SKILL.md): the prune of `[Unreleased]`,
  and its "Review the solution profile" section.
- [curate-security-results](../curate-security-results/SKILL.md): the security test
  snapshot.

This file says the order, how the version is chosen, how the CHANGELOG section is
cut, and what else has to be true before `make release`.

To run every test tier against the release candidate (the integration suites, the
upgrade from the previous release, the security tiers and the rest), use
[release-validation](../release-validation/SKILL.md). The candidate is a commit, so
when validation is part of this release, commit and push after Step 5 as Step 8
shows but without the snapshot, and open the release pull request as a draft; that
commit is what validation tests. Its security snapshot tier then produces Step 6's
snapshot, which Step 8 adds as a second commit before the pull request is marked
ready. Its Continuum tier deploys from the candidate's build (`TEMPLATE_URL=`) rather
than with `FROM_CODE=1` as Step 6 describes, so every tier tests the same artifacts.

## Step 0 — Start from a synced, clean `develop`

```bash
git switch develop
git fetch origin && git fetch github
git rev-parse origin/develop github/develop HEAD   # all three must match
git merge-base --is-ancestor github/main develop && echo "main is in develop"
git status --short                                 # nothing unexpected
```

`origin` is the GitLab mirror and `github` the public repository. If the two
`develop`s differ, push `github/develop` to GitLab first
(`ALLOW_SHARED_BRANCH=1 git push origin github/develop:refs/heads/develop`, a
fast-forward). A fetch from GitLab that fails leaves a stale `origin/develop` that
only looks in sync, so check that it succeeded. If `main` has a commit `develop`
lacks (a fix made on `main` after the previous release), `make release` refuses to
start: merge `main` into `develop` through a pull request as part of this
preparation. If the tree holds changes you did not make, stop and ask whose they
are.

## Step 1 — Choose the version

Use the first of these that applies, and say which rule chose it:

1. **The version the user gave.** It must be a final `X.Y.Z`.
2. **The base of `VERSION`'s pre-release**, when `VERSION` is a development or
   release candidate build of a version not yet released: `0.4.2.dev1` gives `0.4.2`.
3. **The previous release plus one patch**, read from the first `## [x.y.z]` heading
   below `## [Unreleased]` in `CHANGELOG.md`.

Then check it:

```bash
cat VERSION
git describe --tags --abbrev=0 github/main   # the previous release; the new one must be greater
grep -n "^## \[" CHANGELOG.md | head -3      # the new version must not have a section yet
```

If a `## [<x.y.z>]` section or a `v<x.y.z>` tag already exists, this release was
already cut: stop and ask.

## Step 2 — Branch and stamp the version

```bash
git switch -c release/<x.y.z>
make version V=<x.y.z>
cat VERSION                            # exactly <x.y.z>
```

Use `make version` and nothing else: it rewrites `VERSION`, the SDK and CLI package
versions (`pyproject.toml` and `__init__.py` of each) and the solution profile
manifest's `version`, and lists every path it changed. Editing `VERSION` alone
leaves the others behind and fails `make solution-profile-check`. Once `VERSION` is
final, `make solution-profile-check` applies the release rules and stays red until
Step 4 is done. That is expected.

## Step 3 — Prune `[Unreleased]`

Follow [prepare-changelog](../prepare-changelog/SKILL.md) over `[Unreleased]`. Show
the user every entry you dropped and every set you merged, as that skill requires.
If the user asked for the whole preparation in one go, apply the prune and continue;
the list of drops and merges is what they review afterwards.

## Step 4 — Cut the release section

This is the step prepare-changelog stops short of.

1. **Rename the heading** to `## [<x.y.z>] - <YYYY-MM-DD>`, with the day the release
   is expected to be tagged (UTC). Every released section carries its date;
   `make release` refuses a heading without one and notes a date other than the day
   it runs.
2. **Put an empty `## [Unreleased]` above it**, as every release since 0.4.0 has. The
   next change's entry goes there. `make release` refuses to start while
   `[Unreleased]` has any entry, because that change would ship without being in the
   notes.
3. **Upgrade notes.** When the section has items a user updating must act on (`⚠️`
   or "Action required" entries), put a short `Upgrading from <previous>:` paragraph
   and list directly under the heading, as 0.4.1 does, and link the release's
   migration notes in
   [Stack Updates & Upgrades](../../../docs/stack-updates-and-upgrades.md) (for
   example `#v041`). If the items need migration notes and there are none, tell the
   user; do not write them inside this skill.
4. **No template URL block.** LMA publishes only the floating `lma-main.yaml` per
   Region, which the Launch Stack buttons already name, and the version's nested
   templates under `artifacts/lma/<x.y.z>/`; there is no per-version main template
   to list.
5. **Length.** A GitHub Release body is limited to 125,000 characters. `make release`
   cuts a longer section at the last whole entry and links the CHANGELOG for the
   rest, so a long section is not an error, but tell the user if the prune left it
   over the limit (`awk '/^## \[<x.y.z>\]/{f=1;next} /^## \[/{f=0} f' CHANGELOG.md | wc -c`).

Check that only the top of the file moved:

```bash
grep -n "^## \[" CHANGELOG.md | head -3
git diff CHANGELOG.md | grep -E "^@@" | tail -3   # no released section below may change
```

## Step 5 — Review the solution profile

Follow "Review the solution profile" in
[prepare-changelog](../prepare-changelog/SKILL.md#review-the-solution-profile)
against the section you just cut: update the curated files in `solution-profile/`,
add the `changes.yaml` entry whose `action_required` mirrors the section's action
items, and only then set `reviewed_for_version`. Then:

```bash
make solution-profile-check    # release rules ON, validator "valid", cross-checks passed
make solution-profile-build    # run twice: the .sha256 must not change
```

## Step 6 — Record the security test snapshot

Follow [curate-security-results](../curate-security-results/SKILL.md): against a
non-production stack built from the release commit, which the user names, run
`AWS_PROFILE=default make security-results STACK=<name> REGION=<region> SNAPSHOT=1`,
read the snapshot and commit `security/test-results/<x.y.z>/`. When no stack is
available, say so in the release pull request rather than leaving it unexplained;
`make release` notes a missing snapshot but does not stop on it.

The AWS Continuum penetration test is the release's manual, billed tier
(`make stacktest-continuum`; see [run-security-tests](../run-security-tests/SKILL.md)).
Ask the user whether it runs for this release; never start its job (`CONFIRM=1`)
without their approval of the cost in this conversation. It deploys its own
disposable stack from the release commit (`FROM_CODE=1`) in `us-east-1`, and a job
runs for many hours, so start it early in the cycle. Once its findings are triaged
and their fixes merged, add `CONTINUUM_DIR=scratch/continuum/<run id>` (and
`CONTINUUM_TASK_HOURS_USED=<hours>`) to the snapshot command above, as
curate-security-results describes. Without it, `continuum.md` records the test as
not run; say in the release pull request why it did not run.

## Step 7 — Check what CI does not

When [release-validation](../release-validation/SKILL.md) ran on the candidate, its
tier A has run these checks on that commit; record its result here instead.

The release pull request's CI runs the suites the change needs, and the push to
`develop` after it merges runs all of them (CLAUDE.md, "Testing"), so do not run
the full suites locally. Do run:

```bash
make solution-profile-check
python3 -m pytest -q scripts/tests/test_release.py
```

and, as CLAUDE.md lists, anything CI does not cover that the cycle touched (for
example `make docker-build-check*` for changed images).

## Step 8 — Commit and open the release pull request

The release commit holds `VERSION`, the stamped version files, `CHANGELOG.md`,
`solution-profile/` and `security/test-results/<x.y.z>/`, and nothing else; when
release-validation ran, the snapshot is a second commit instead (below), and the pull
request also carries any fix it cherry-picked onto the release branch. Check
with `git status --short`.

```bash
git add VERSION CHANGELOG.md \
  lib/lma_sdk/pyproject.toml lib/lma_sdk/lma_sdk/__init__.py \
  lib/lma_cli_pkg/pyproject.toml lib/lma_cli_pkg/lma_cli/__init__.py \
  solution-profile
git add security/test-results/<x.y.z>   # only when Step 6 recorded a snapshot
git status --short          # only release-preparation paths
git commit -m "chore(release): <x.y.z>"
git push github HEAD:release/<x.y.z>
```

When [release-validation](../release-validation/SKILL.md) ran, the first commit
(everything above but the snapshot) was made and pushed after Step 5, and the draft
pull request is already open: in the candidate worktree where release-validation
wrote the snapshot, add it as its own commit (`git add security/test-results/<x.y.z>` and
`git commit -m "chore(security): add the <x.y.z> security test snapshot"`), push with
`git push github HEAD:release/<x.y.z>`,
and mark the pull request ready.

Ask before you commit or push unless the user's request already said to. Open the
pull request to `develop` titled `chore(release): <x.y.z>`, as 0.4.1's (#1399) was.
Commit messages and the pull request are public: write them at summary level, and
follow CLAUDE.md's Security Disclosure Hygiene. After it merges, push
`github/develop` to GitLab so both remotes match.

## Step 9 — Report, and hand over

Report the version and the rule that chose it, the CHANGELOG drops and merges,
whether the section is over GitHub's length limit, the solution profile changes,
the security snapshot (or why there is none), and the pull request. Say whether
[release-validation](../release-validation/SKILL.md) ran on the candidate, and where
its record is. Then hand over to the [release](../release/SKILL.md) skill,
starting with `make release DRY_RUN=1` once the pull request has merged and both
remotes match.
