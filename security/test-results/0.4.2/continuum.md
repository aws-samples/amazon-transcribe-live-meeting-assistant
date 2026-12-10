# AWS Continuum penetration test

An AWS Security Agent (AWS Continuum) penetration test of a disposable deployment of this release, which probed the web UI, the GraphQL API, the transcriber and the MCP endpoints as signed-in Admin, User and Participant accounts. This record carries counts only. Which finding is which, its kind, title, description, endpoint and reproduction detail, and which change addressed it, are not published.

## Run

| Field | Value |
|---|---|
| Run date (UTC) | 2026-12-10 |
| Job status | COMPLETED |
| Task hours used | 19.9 |
| Task-hour cap (`MAX_TASK_HOURS`) | 20 |
| Ended by the cap | not indicated by the export |

## Findings

37 reported, 27 marked false positive by the service. The counts below cover the 10 that are not.

| Risk level | Count |
|---|---|
| Critical | 0 |
| High | 0 |
| Medium | 8 |
| Low | 2 |
| Informational | 0 |
| Unknown | 0 |

| Validation status | Count |
|---|---|
| Confirmed | 8 |
| Not validated | 2 |
| Validating | 0 |
| Not reproduced | 0 |
| Validation failed | 0 |

## Dispositions

Fixed: 9; accepted: 1. Every finding that is not a false positive was given a disposition by the maintainers before this record was written.
