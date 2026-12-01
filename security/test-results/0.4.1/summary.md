# LMA security test snapshot: 0.4.1

Counts only, curated by `scripts/security/curate_snapshot.py` from the local reports of `make security-results`. What each test checks, and how to read this file, is in [Security Testing](../../../docs/security-testing.md#release-snapshots).

## Provenance

| Field | Value |
|---|---|
| Release version (`VERSION`) | `0.4.1` |
| Snapshot written | 2026-12-01 |
| Stack version (its template description) | 0.4.1 |
| SRT (static analysis, dependencies, infrastructure as code) | measured 2026-12-01, tests at commit `4066df8539dcef982618a01bcb7d8903469de7a5` |
| Static role checks | measured 2026-12-01, tests at commit `4066df8539dcef982618a01bcb7d8903469de7a5` |
| Live access tests | measured 2026-12-01, tests at commit `4066df8539dcef982618a01bcb7d8903469de7a5` |
| ZAP DAST | measured 2026-12-01, tests at commit `4066df8539dcef982618a01bcb7d8903469de7a5` |

## Results

| Test | Result |
|---|---|
| SRT (static analysis, dependencies, infrastructure as code) | Critical and High: 0 open, 0 reopened, 200 suppressed; all priorities: 11469 open, 6584 suppressed |
| Static role checks | passed: 1107 passed, 0 failed |
| Live access tests | 793 passed, 0 failed, 2 not run |
| ZAP DAST | 3 of 3 targets scanned; High 0, Medium 1 |

## SRT (static analysis, dependencies, infrastructure as code)

Findings by priority and status. *Suppressed* findings were marked suppressed in triage; the lines below the table say how many carry a recorded reason.

| Priority | Open | Reopened | Suppressed | Resolved |
|---|---|---|---|---|
| Critical | 0 | 0 | 0 | 0 |
| High | 0 | 0 | 200 | 96 |
| Medium | 95 | 0 | 94 | 151 |
| Low | 11372 | 0 | 6288 | 7659 |
| Info | 2 | 0 | 2 | 7 |
| **Total** | 11469 | 0 | 6584 | 7913 |

Suppressed with a recorded decision: 6584; suppressed without a reason: 0.
Decisions tracked in `.srt/suppressions.json`: 14497.

## Static role checks

The role matrix against the schema, the Cognito template and the docs, the AppSync contract and sharing tests, and the unit tests of the live tests' helpers.

| Outcome | Passed | Failed | Errors | Skipped |
|---|---|---|---|---|
| passed | 1107 | 0 | 0 | 1 |

## Live access tests

| Suite | Passed | Failed | Not run |
|---|---|---|---|
| AppSync role matrix | 346 | 0 | 0 |
| AppSync authentication | 197 | 0 | 2 |
| AppSync backend-only operations | 150 | 0 | 0 |
| Meeting access | 67 | 0 | 0 |
| Other entry points | 33 | 0 | 0 |
| **Total** | 793 | 0 | 2 |

Checks not run, and why:

- AppSync authentication, 2 check(s): LMA_SECTEST_NO_CLIENT_CHANGE is set: the web UI app client is not changed

A check not run is not a pass: the condition it needs was absent on the stack.

Tests run: 30; failed: 0; skipped as a whole: 2. A skipped test records no check, so its checks are in none of the counts above.
- 1 test(s) skipped: LMA_SECTEST_NO_CLIENT_CHANGE is set: the web UI app client is not changed
- 1 test(s) skipped: the stack serves no /vnc/* path (Virtual Participant launch type MICROVM)

## ZAP DAST

Scan mode: passive. WARN-only: alerts are reported and do not fail the run. Rules are ZAP's rule outcomes; alerts are counted by risk after the triage in `scripts/security/zap-rules.conf`.

| Target | PASS | WARN | FAIL | IGNORE | INFO | High | Medium | Low | Informational |
|---|---|---|---|---|---|---|---|---|---|
| graphql | 119 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| web | 60 | 5 | 0 | 3 | 0 | 0 | 1 | 2 | 3 |
| mcp | 119 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

## Not run in this snapshot

- ZAP active scan: not run (the snapshot's scan is passive).

## What these tests do not exercise

- GraphQL subscriptions are held to the role matrix by the schema contract test only; no live test opens one.
- The ASR MicroVM sessions and the MicroVM viewer tokens are reached only through the operations the live tests call. The Virtual Participant launch state machine is reached through startVirtualParticipant; test_vp_launch_access.py checks that the web UI's identity pool credentials are refused it, and who may start, list and cancel a Virtual Participant.
- The browser extension and the Desktop Capture App are covered by their own unit tests, not by these tests.
- Token revocation after sign-out, TLS protocol versions and rate limits are not tested.
- ZAP sends HTTP requests only; it does not scan the WebSocket transcriber.
