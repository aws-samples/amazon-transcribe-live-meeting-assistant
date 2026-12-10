# LMA security test snapshot: 0.4.2

Counts only, curated by `scripts/security/curate_snapshot.py` from the local reports of `make security-results`. What each test checks, and how to read this file, is in [Security Testing](../../../docs/security-testing.md#release-snapshots).

## Provenance

| Field | Value |
|---|---|
| Release version (`VERSION`) | `0.4.2` |
| Snapshot written | 2026-12-10 |
| Stack version (its template description) | 0.4.2 |
| SRT (static analysis, dependencies, infrastructure as code) | measured 2026-12-10, tests at commit `a3e85a65265bb3bcd7558901a96b45ea430531e1` |
| Static role checks | measured 2026-12-10, tests at commit `a3e85a65265bb3bcd7558901a96b45ea430531e1` |
| Live access tests | measured 2026-12-10, tests at commit `a3e85a65265bb3bcd7558901a96b45ea430531e1` |
| ZAP DAST | measured 2026-12-10, tests at commit `a3e85a65265bb3bcd7558901a96b45ea430531e1` |
| AWS Continuum penetration test | not run |

## Results

| Test | Result |
|---|---|
| SRT (static analysis, dependencies, infrastructure as code) | Critical and High: 33 open, 0 reopened, 177 suppressed; all priorities: 12417 open, 8719 suppressed |
| Static role checks | passed: 1293 passed, 0 failed |
| Live access tests | 857 passed, 0 failed, 0 not run |
| ZAP DAST | 3 of 3 targets scanned; High 0, Medium 1 |
| [AWS Continuum penetration test](./continuum.md) | not run |

## SRT (static analysis, dependencies, infrastructure as code)

Findings by priority and status. *Suppressed* findings were marked suppressed in triage; the lines below the table say how many carry a recorded reason.

| Priority | Open | Reopened | Suppressed | Resolved |
|---|---|---|---|---|
| Critical | 0 | 0 | 0 | 0 |
| High | 33 | 0 | 177 | 19 |
| Medium | 107 | 0 | 128 | 29 |
| Low | 12275 | 0 | 8412 | 1829 |
| Info | 2 | 0 | 2 | 2 |
| **Total** | 12417 | 0 | 8719 | 1879 |

Suppressed with a recorded decision: 8719; suppressed without a reason: 0.
Decisions tracked in `.srt/suppressions.json`: 10598.

## Static role checks

The role matrix against the schema, the Cognito template and the docs, the AppSync contract and sharing tests, and the unit tests of the live tests' helpers.

| Outcome | Passed | Failed | Errors | Skipped |
|---|---|---|---|---|
| passed | 1293 | 0 | 0 | 0 |

## Live access tests

| Suite | Passed | Failed | Not run |
|---|---|---|---|
| AppSync role matrix | 359 | 0 | 0 |
| AppSync authentication | 205 | 0 | 0 |
| AppSync backend-only operations | 159 | 0 | 0 |
| Meeting access | 74 | 0 | 0 |
| Other entry points | 60 | 0 | 0 |
| **Total** | 857 | 0 | 0 |

A check not run is not a pass: the condition it needs was absent on the stack.

Tests run: 38; failed: 0; skipped as a whole: 1. A skipped test records no check, so its checks are in none of the counts above.
- 1 test(s) skipped: the stack serves no /vnc/* path (Virtual Participant launch type MICROVM)

## ZAP DAST

Scan mode: passive. WARN-only: alerts are reported and do not fail the run. Rules are ZAP's rule outcomes; alerts are counted by risk after the triage in `scripts/security/zap-rules.conf`.

| Target | PASS | WARN | FAIL | IGNORE | INFO | High | Medium | Low | Informational |
|---|---|---|---|---|---|---|---|---|---|
| graphql | 119 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| web | 61 | 5 | 0 | 2 | 0 | 0 | 1 | 2 | 3 |
| mcp | 119 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

## Not run in this snapshot

- ZAP active scan: not run (the snapshot's scan is passive).
- AWS Continuum penetration test: no triaged export was given (it is run by hand, once per release).

## What these tests do not exercise

- GraphQL subscriptions are held to the role matrix by the schema contract test only; no live test opens one.
- The ASR MicroVM sessions and the MicroVM viewer tokens are reached only through the operations the live tests call. The Virtual Participant launch state machine is reached through startVirtualParticipant; test_vp_launch_access.py checks that the web UI's identity pool credentials are refused it, and who may start, list and cancel a Virtual Participant.
- The browser extension and the Desktop Capture App are covered by their own unit tests, not by these tests.
- Token revocation after sign-out, TLS protocol versions and rate limits are not tested.
- ZAP sends HTTP requests only; it does not scan the WebSocket transcriber.
