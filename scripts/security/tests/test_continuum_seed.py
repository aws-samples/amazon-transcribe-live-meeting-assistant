# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline tests of scripts/security/continuum_seed.py.

The driver's run is tested with this module replaced, so these tests hold what it
relies on: the live access tests' helpers and the synthetic meeting kit keep the
names it calls, and the transcript lines it writes match the schema's input. A
rename in any of them would otherwise first show in a billed run's set-up, after
the stack has deployed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import continuum_seed as seed  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA = REPO_ROOT / "lma-ai-stack" / "source" / "appsync" / "schema.graphql"


@pytest.fixture(scope="module")
def modules():
    pytest.importorskip("boto3")
    return seed._modules()


def test_the_helpers_it_calls_exist(modules):
    rbac, probe, kit = modules
    for name in ("Deployment", "RoleUser", "create_role_users", "sign_in"):
        assert hasattr(rbac, name), f"role_access_probe.{name}"
    for name in (
        "Meeting",
        "SHARE",
        "ADD_SEGMENT",
        "sigv4_graphql",
        "as_user",
        "wait_until",
        "ProbeError",
    ):
        assert hasattr(probe, name), f"security_access_probe.{name}"
    assert isinstance(probe.SHARE_WAIT_SECONDS, (int, float))
    for name in ("create", "seed", "calls_input", "shared_with"):
        assert callable(getattr(probe.Meeting, name)), f"Meeting.{name}"
    assert callable(kit.find_meeting)
    import meeting_cleanup  # importable once _modules() has set the path

    assert callable(meeting_cleanup.delete_meeting)


def test_create_role_users_takes_the_prefix_this_module_passes(modules):
    import inspect

    rbac, _probe, _kit = modules
    params = inspect.signature(rbac.create_role_users).parameters
    assert "prefix" in params
    assert params["prefix"].default == rbac.USER_PREFIX != seed.USER_PREFIX


def test_every_meeting_it_quotes_has_enough_spoken_turns_with_a_known_channel(modules):
    for _label, owner, shared, source in seed.MEETINGS:
        assert owner in ("Admin", "User") and shared in ("", "Participant")
        lines = seed.transcript_lines(source)
        assert len(lines) == seed.LINES_PER_MEETING, source
        assert {channel for _speaker, channel, _text in lines} <= {"LOCAL", "REMOTE"}


def test_the_segment_input_uses_only_fields_the_schema_declares():
    schema = SCHEMA.read_text(encoding="utf-8")
    body = schema.split("input AddTranscriptSegmentInput", 1)[1].split("}", 1)[0]
    declared = {line.strip().split(":", 1)[0] for line in body.splitlines() if ":" in line}
    sent = seed.segment_input("call-1", "owner@example.invalid", 0, "Speaker", "REMOTE", "text")
    assert set(sent) <= declared, set(sent) - declared
    assert sent["SegmentId"] == "continuum-seg-1" and sent["EndTime"] > sent["StartTime"]


def test_its_accounts_are_outside_the_live_tests_sweep():
    assert seed.USER_PREFIX == "continuum-"
    assert not seed.USER_PREFIX.startswith("integ-rbac-")
    assert [role for _label, role in seed.ACCOUNTS] == ["Admin", "User", "Participant"]
