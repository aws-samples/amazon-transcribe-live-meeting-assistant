# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The test accounts and meetings ``continuum_pentest.py`` gives the service.

Reuses the live access tests' helpers (``integ-tests/role_access_probe.py`` and
``security_access_probe.py``) and the synthetic meeting kit
(``scripts/synthetic_meetings/``), so the accounts and meetings are made the way
those tests make theirs:

* one account in each role (Admin, User, Participant), with the username prefix
  ``continuum-`` so that ``make stacktest-rbac``'s two-hour sweep of its own
  ``integ-rbac-`` accounts never deletes them during a job that runs for hours;
* three meetings made through the meeting pipeline, each with a few lines of a
  fictional synthetic meeting: one owned by the User account and shared with the
  Participant account, one owned by the User account and shared with nobody, and
  one owned by the Admin account.

Every function takes a ``Deployment`` (``deployment()``), needs boto3 and, to
share a meeting, ``pycognito`` (``integ-tests/requirements.txt``). Nothing here
is imported by the offline tests' run of the driver, which replaces it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
INTEG_TESTS = REPO_ROOT / "integ-tests"
SYNTHETIC = REPO_ROOT / "scripts" / "synthetic_meetings"

USER_PREFIX = "continuum-"
ACCOUNTS: tuple[tuple[str, str], ...] = (
    ("admin", "Admin"),
    ("user", "User"),
    ("participant", "Participant"),
)

#: (label, owner role, role it is shared with or "", synthetic meeting it quotes)
MEETINGS: tuple[tuple[str, str, str, str], ...] = (
    ("shared", "User", "Participant", "retrospective"),
    ("private", "User", "", "sprint_planning"),
    ("admin", "Admin", "", "incident_review"),
)
#: Transcript lines written to each meeting, beyond the probe's own one line.
LINES_PER_MEETING = 6


def _modules():
    for path in (INTEG_TESTS, SYNTHETIC):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import kit  # pylint: disable=import-outside-toplevel
    import role_access_probe as rbac  # pylint: disable=import-outside-toplevel
    import security_access_probe as probe  # pylint: disable=import-outside-toplevel

    return rbac, probe, kit


def deployment(stack: str, region: str) -> Any:
    rbac, _probe, _kit = _modules()
    return rbac.Deployment.find(stack, region)


def create_users(dep: Any, run_id: str) -> list[dict]:
    """One account per role, named ``continuum-<label>-<run id>@<domain>``.

    Returns ``{"role", "username", "password"}`` for each. The caller stores the
    passwords in Secrets Manager and nowhere else.
    """
    rbac, _probe, _kit = _modules()
    users = rbac.create_role_users(dep, run_id, ACCOUNTS, prefix=USER_PREFIX)
    return [{"role": u.role, "username": u.username, "password": u.password} for u in users]


def delete_users(dep: Any, usernames: list[str]) -> list[str]:
    """Delete the accounts; returns the ones that are still there."""
    cognito = dep.session.client("cognito-idp")
    left = []
    for name in usernames:
        try:
            cognito.admin_delete_user(UserPoolId=dep.pool_id, Username=name)
        except cognito.exceptions.UserNotFoundException:
            pass
        except Exception:  # noqa: BLE001 - reported, so every account is tried
            left.append(name)
    return left


def transcript_lines(
    meeting_name: str, count: int = LINES_PER_MEETING
) -> list[tuple[str, str, str]]:
    """The first ``count`` spoken turns of a synthetic meeting, as (speaker, channel, text)."""
    _rbac, _probe, kit = _modules()
    meeting = kit.find_meeting(meeting_name)
    return [(t.name, meeting.speaker(t.name).channel, t.text) for t in meeting.turns[:count]]


def segment_input(
    call_id: str, owner: str, index: int, speaker: str, channel: str, text: str
) -> dict:
    """An ``addTranscriptSegment`` input, as the meeting pipeline writes a final line."""
    start = 2.0 + index * 6.0
    return {
        "CallId": call_id,
        "Status": "TRANSCRIBING",
        "SegmentId": f"continuum-seg-{index + 1}",
        "StartTime": start,
        "EndTime": start + 5.5,
        "Transcript": text,
        "IsPartial": False,
        "Channel": channel,
        "Speaker": speaker,
        "Owner": owner,
    }


def seed_meetings(dep: Any, users: list[dict]) -> list[dict]:
    """Create and fill the three meetings; returns ``{"label", "call_id", "created_at"}`` for each.

    A meeting is recorded in the result as soon as it exists, so a failure part
    way leaves the ones made so far for the caller to delete; the exception
    carries them in ``made``.
    """
    rbac, probe, _kit = _modules()
    by_role = {u["role"]: rbac.RoleUser(u["role"], u["username"], u["password"]) for u in users}
    made: list[dict] = []
    try:
        for label, owner_role, shared_role, source in MEETINGS:
            owner = by_role[owner_role]
            meeting = probe.Meeting(dep, owner)
            meeting.create()
            made.append(
                {
                    "label": label,
                    "call_id": meeting.call_id,
                    "created_at": meeting.created_at,
                }
            )
            meeting.seed()
            for i, (speaker, channel, text) in enumerate(transcript_lines(source)):
                body = segment_input(meeting.call_id, owner.username, i, speaker, channel, text)
                status, answer = probe.sigv4_graphql(
                    dep.session, dep.graphql_url, probe.ADD_SEGMENT, {"input": body}
                )
                if status != 200 or answer.get("errors"):
                    raise probe.ProbeError(f"writing a transcript line failed (HTTP {status})")
            if shared_role:
                recipient = by_role[shared_role].username
                if not owner.tokens:
                    rbac.sign_in(dep, owner)
                status, answer = probe.as_user(
                    dep,
                    owner,
                    probe.SHARE,
                    {"calls": meeting.calls_input(), "to": recipient},
                )
                shared = probe.wait_until(
                    lambda m=meeting, r=recipient: r in m.shared_with(),
                    probe.SHARE_WAIT_SECONDS,
                )
                if status != 200 or answer.get("errors") or not shared:
                    raise probe.ProbeError(f"sharing the {label} meeting failed (HTTP {status})")
    except Exception as exc:
        exc.made = made  # type: ignore[attr-defined]
        raise
    return made


def delete_meetings(dep: Any, meetings: list[dict]) -> list[str]:
    """Delete the meetings as the product deletes one; returns the CallIds not fully removed."""
    sys.path.insert(0, str(INTEG_TESTS))
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    left = []
    for m in meetings:
        ok = meeting_cleanup.delete_meeting(
            dep.stack_name,
            m["call_id"],
            session=dep.session,
            created_at=m.get("created_at") or None,
        )
        if not ok:
            left.append(m["call_id"])
    return left
