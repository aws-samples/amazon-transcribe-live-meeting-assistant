---
name: srt-security-scan
description: "Use when running the SRT static security scan (make srt-setup, make srt-scan), when the srt_security_review GitLab job fails, and when triaging its findings: fix in code, or record a suppression in .srt/suppressions.json with a public-safe rationale."
---

# SRT Security Scan — LMA (running, triaging, suppressing)

Use this skill to run the [Sample Security Review Tool
(SRT)](https://github.com/aws-samples/sample-security-review-tool) over the
repository, to reproduce a failing `srt_security_review` job, and to dispose of
what it reports: **fix** the code, or **suppress** a finding with a recorded
reason. `docs/security-scanning.md` is the reference for the targets and files;
this skill is the procedure and its traps.

SRT reads the repository; it does not call a deployed stack. The tests that do
(the live access tests and the OWASP ZAP scan) are in
[run-security-tests](../run-security-tests/SKILL.md), and the counts-only
snapshot committed for each release is in
[curate-security-results](../curate-security-results/SKILL.md).
`make security-results` runs SRT together with those.

## This repository is public, and so is everything SRT leaves behind

`.srt/suppressions.json` is committed, so every `suppressionReason` in it is
published, and so is every `# nosec`, `# noqa` and `# nosemgrep` comment, every
Checkov skip and every cfn-nag `reason:`. Follow "Security Disclosure Hygiene"
in `CLAUDE.md` for all of them:

- Write a rationale as **a statement about the code as it stands**: the control
  that is in place, the parameter that governs it, or why the rule does not
  match this call site. Never write it as an analysis of what would otherwise be
  reachable, and never describe impact, preconditions or severity.
- Do not copy scan output (`.srt/issues.json`, `.srt/dashboard.html`, the
  `*-summary.json` files) into an issue, a PR, a commit, `docs/` or a chat
  that leaves the session. Report counts.
- A commit that changes the decisions says so neutrally, for example
  `chore(security): update SRT review decisions`. A code fix for a real finding
  is written as the control now in place.

This skill describes the tool and the procedure. It deliberately names no
finding, suppression or file of this repository as an example.

## Where SRT runs

- **GitLab CI only**, in the `srt_security_review` job of `.gitlab-ci.yml`, on
  merge requests that target `develop`. It runs `make srt-setup` then `make
  srt-scan` on a `size:large` runner and keeps the issue database, dashboard and
  scanner summaries as one-week artifacts.
- **Not on GitHub.** `.github/workflows/code-checks.yml` does not run SRT, so a
  GitHub pull request is merged without an SRT result, and nothing runs SRT on
  a `develop` push. Run it locally when a change touches what it scans (Python,
  templates, dependency manifests, workflows) and you need the answer before
  merging.
- **Locally**, and as part of `make security-results`.

`scripts/srt/run.py` runs `./srt assess -y -p <repo> --no-diagrams
--no-threat-models --no-license-update` and then looks for SRT's own summary
line `Open: 0`. Any other count is a failure **in CI** (`CI`, `GITLAB_CI` or
`GITHUB_ACTIONS` set: exit 1); **locally** it prints a warning and exits 0. So a
local exit status of 0 says nothing; read the summary. `run.py` does not filter
by priority itself; which priorities SRT counts in that line is SRT's
behaviour and is not recorded in this repository.

## Setting up

```bash
make srt-setup     # download the SRT binary into .srt/ and configure it
make srt-scan      # seed .srt/issues.json if absent, then run the assessment
```

- **The first setup on a host is interactive.** Without a CI flag,
  `scripts/srt/setup.py` runs `./srt config`, which asks for an AWS profile and
  a telemetry choice. Run it once in a real terminal. A Bash tool call, a `!`
  command in a Claude Code session and any backgrounded command have no TTY,
  and the prompts cannot complete there. Once `.srt/srtconfig.json` exists,
  later setups do not prompt unless the scanner venv has to be rebuilt.
- **Know what each CI flag does before setting one locally.** `CI=1` switches
  `setup.py` to its non-interactive path: it drives `./srt config` through
  `pexpect` (which must be installed), writes `~/.aws/config` with a `[default]`
  section if the file does not exist, and writes `.srt/srtconfig.json` from
  `AWS_PROFILE` and `AWS_DEFAULT_REGION`. It also makes `make srt-scan` exit 1
  on findings, which is how you reproduce the CI verdict.
  **Never set `GITLAB_CI` or `GITHUB_ACTIONS` locally.** When either is set,
  `setup.py` takes the host for a CI runner and writes placeholder AWS
  credentials into
  `~/.aws/credentials` while `srt config` runs, when neither the environment nor
  `~/.aws/config` names a credential source. On a host whose credentials come
  from an instance role, that placeholder shadows the role for every process
  sharing the home directory; it is removed when setup ends, but not if setup is
  killed. If AWS calls start failing with `InvalidClientTokenId`, look for
  `SRT-CI-PLACEHOLDER` in `~/.aws/credentials` and remove that file if it is the
  placeholder.
- **The scanner venv is built with Python 3.13**, the version of the CI image,
  because Bandit reports different findings, some on different lines, under
  other versions. `setup.py` uses `python3.13` from `PATH` or `SRT_PYTHON`, and
  rebuilds a venv built with another version. Without 3.13 it warns and uses
  the default `python3`, and a local scan can then disagree with CI.
- **`make srt-setup` installs the latest SRT release** unless `SRT_VERSION` is
  set (for example `SRT_VERSION=v1.0.2`). A new SRT release or new scanner
  rules can change the findings on an unchanged tree. If findings appear in
  files nobody changed, compare `.srt/srt --version` with the version that last
  passed before looking for a commit that caused them.
- A full scan takes several minutes and prints nothing until it finishes.
  Redirect it to a log file outside the worktree and run it in the background.

## Make a local scan match CI

CI scans a clean checkout. A working tree also holds gitignored build output
(`.aws-sam/`, packaged `out/` directories, vendored Lambda-layer trees,
`node_modules/`) full of third-party code and packaged templates with their
comments stripped, which produce findings CI never sees.

```bash
make srt-clean-preview   # what would be removed
make srt-clean           # remove it (keeps the SRT binary, venv and decisions)
```

To check one finding by hand, ask whether its file is in the CI checkout:

```bash
git ls-files --error-unmatch <path>    # exit 0: tracked, so CI sees it
git check-ignore -q <path> && echo "gitignored: local only"
```

Never record a suppression for a gitignored path, and never for a packaged
template under `.aws-sam/`: it matches nothing in CI, and `sam package` drops the
inline Checkov and cfn-nag suppressions that the source template carries, so a
packaged copy reports every one of them.

## Where the decisions live

| File | Tracked | Role |
|---|---|---|
| `.srt/suppressions.json` | yes | The review decisions: each suppressed finding with its `suppressionReason` |
| `.srt/issues.json` | no | SRT's working database, rewritten by every assessment |

`make srt-seed` (run by `make srt-scan`) copies `.srt/suppressions.json` to
`.srt/issues.json` **only if `.srt/issues.json` does not exist**. A local
database from an older scan is therefore kept as it is, with whatever statuses
it holds. To start again from the committed decisions, as CI does:

```bash
rm .srt/issues.json && make srt-scan
```

Statuses are `Open`, `suppressed`, `resolved` and `reopened`. Only `suppressed`
is carried into the tracked file: `make srt-save-suppressions` writes every
`suppressed` entry of `.srt/issues.json`, sorted, to `.srt/suppressions.json`.
A `resolved` finding that is detected again comes back as `reopened`, so a
finding you mean to keep quiet must be `suppressed` with a reason; one you fixed
needs no entry.

`make srt-fix` opens `.srt/dashboard.html` for triage, or prints `srt status
-a` on a host with no display. The hint it prints about committing
`.srt/issues.json` is out of date: that file is gitignored, and
`make srt-save-suppressions` is how decisions reach the tracked file.

## Triage: fix or suppress

Default to fixing. Suppress only when one of these holds, and say which in the
reason, in terms of the code:

- **The checker cannot see a property that is set**, for example a value set
  through `Fn::If` or a nested-stack parameter that the template check does not
  resolve. Name the property and where it is set.
- **The rule's heuristic matches something it was not written for**, for
  example Bandit's hardcoded-password checks matching an identifier that merely
  contains `token` or `password`. Prefer renaming over suppressing when the
  name is yours to change.
- **The configuration is intended and governed elsewhere**: name the control or
  the parameter that governs it.

Then re-scan and confirm the finding is gone or `Suppressed`.

## The two ways to record a suppression

**Inline, next to the code**, where the scanner supports it; the reason travels
with the line:

| Scanner | Pragma |
|---|---|
| Bandit | `# nosec B602 - <reason>` on the flagged line |
| Ruff (not Bandit) | `# noqa: S602` |
| Semgrep | `# nosemgrep: <rule-id>` on the line before, or the flagged line |
| Checkov | `# checkov:skip=CKV_AWS_<n>: <reason>` in the resource |
| cfn-nag | `Metadata: cfn_nag: rules_to_suppress:` with `id` and `reason` |

Bandit parses the text after `nosec` rather than pattern-matching it, and some
shapes do something other than what they look like:

- A lowercase or unknown id (`# nosec b602`, `# nosec B9999`) resolves to no
  check, and an empty set means **every** check on that line is suppressed.
- Two ids need a comma **and a space** or just a space (`# nosec B602, B603`).
  Written `B602,B603` they parse as one token and only the last survives.
- A word in the reason that is a Bandit plugin name (`random`, `eval`,
  `pickle`, `md5`, `marshal`, `ciphers`, `ftplib`, `telnetlib`,
  `trojansource`) widens the suppression to that plugin too. Keep those words
  out of the reason.
- On a multi-line string, the pragma has to be on a line inside the node; on
  the opening line it becomes part of the string, suppresses nothing, and ships
  the comment text as data.
- A comment that merely quotes a pragma is a live pragma for its line.

A Semgrep rule can also match the comment that explains it; re-scan after
writing one.

**In `.srt/suppressions.json`**, for findings with no inline form (template
checks from SRT's security matrix, dependency findings, files without comment
syntax): set the finding's `status` to `suppressed` and add a
`suppressionReason` in the dashboard, or by editing `.srt/issues.json`, then:

```bash
make srt-save-suppressions
git add .srt/suppressions.json
```

Copy the finding's identifying fields exactly as the scan wrote them; SRT
matches a recorded decision to a new finding on those fields, and for
line-keyed scanners on the line too, so a decision for code that has moved by a
few lines reappears as `Open` and has to be made again.

Do not hand-write a decision for a finding the scan has not produced: it shields
nothing today and would pre-approve a future finding of that check in that
file. When you fix a finding in code, or add an inline pragma for it, remove
its entry from the tracked file in the same change.

## Finishing

1. `rm .srt/issues.json && make srt-scan` and confirm the summary shows
   `Open: 0` for tracked files (gitignored noise may remain locally).
2. Commit `.srt/suppressions.json` and any source edits together; never commit
   anything else under `.srt/`.
3. In the PR description, give counts (fixed, suppressed, removed decisions) and
   the files, with rationale written as statements about the code.
4. If the change goes through GitHub only, say in the PR that SRT was run
   locally, at which SRT version and commit, since no GitHub check runs it.
