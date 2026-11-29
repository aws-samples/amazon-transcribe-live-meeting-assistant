# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The checks a meeting runs: its playbook's, or the default ones (docs/live-guidance.md).

A meeting running a playbook (docs/meeting-playbooks.md) is given only the
checks its playbook names, the model is told so, the playbook's assertiveness
sets the threshold, and its item rate is never more than the deployment's. A
meeting without one runs the default checks (DEFAULT_GUIDANCE_CHECKS), and the
model is told those, with what each looks for. The meeting page reads which
through meetingGuidanceStatus. Uses the recorded meeting and fakes of
test_index.py.
"""

from __future__ import annotations

import copy

import pytest
from test_index import CALL_ID, OWNER, RECORDED, answer, ask, automatic, index, world  # noqa: F401

pure = index.pure
playbook_rules = index.playbook_rules


def playbook_meeting(checks, **guidance):
    meeting = copy.deepcopy(RECORDED["meeting"])
    meeting["Playbook"] = {
        "SkillId": "sprint-planning",
        "Guidance": {"Checks": list(checks), **guidance},
    }
    return meeting


def clarify():
    return ask(type="clarify", itemId=None, subject="soon", title="Clarify soon")


def missing_owner():
    return ask(
        type="action_missing_owner",
        itemId=None,
        subject="status page",
        title="Nobody owns the status page update",
        body="Someone should update it, said Nia; nobody took it on.",
    )


def prepared_text(state) -> str:
    (call,) = state["bedrock"].calls
    return call["messages"][0]["content"][0]["text"]


def checks_block(prepared: str) -> str:
    return prepared.split("<guidance_checks>", 1)[1].split("</guidance_checks>", 1)[0]


def test_a_playbook_meeting_is_given_only_the_checks_its_playbook_names(world):  # noqa: F811
    state = world(
        meeting=playbook_meeting(["clarify"]), answers=[answer(guidance=[ask(), clarify()])]
    )
    assert automatic()["published"] == 1
    assert [p["type"] for p in state["published"]] == ["clarify"]
    block = checks_block(prepared_text(state))
    assert "runs a playbook" in block and "- clarify:" in block and "ask_question" not in block


def test_a_meeting_without_a_playbook_runs_the_default_checks(world):  # noqa: F811
    state = world(answers=[answer(guidance=[ask(), clarify(), missing_owner()])])
    assert automatic()["published"] == 2
    assert sorted(p["type"] for p in state["published"]) == [
        "action_missing_owner",
        "ask_question",
    ]
    block = checks_block(prepared_text(state))
    assert "no playbook" in block
    for check in playbook_rules.DEFAULT_GUIDANCE_CHECKS:
        assert f"- {check}:" in block
    assert "- clarify:" not in block


def test_the_default_checks_are_the_documented_ones():
    assert pure.DEFAULT_RUN_TYPES == (
        "action_missing_owner",
        "action_missing_due_date",
        "ask_question",
        "uncovered_topic",
        "risk_probe",
        "time_check",
    )
    assert set(pure.DEFAULT_RUN_TYPES) <= set(pure.RUN_TYPES)
    assert set(pure.CHECK_DEFINITIONS) == set(pure.RUN_TYPES)


def test_a_gap_is_held_to_the_conversation_having_moved_on():
    # The calibration a run is given for a missing owner, date or answer: sure only
    # once the topic is past, and never when a recap gives what is missing.
    block = pure.checks_block(pure.Settings())
    assert "0.9 when the conversation has moved on" in block
    assert "wait for the next run" in block
    assert "a recap later in the transcript included" in block


def test_without_a_planned_length_a_topic_is_late_once_the_meeting_moves_past_it():
    line = pure.time_line(120.0, None)
    assert "do not report time_check" in line
    assert "moved on to a later agenda item" in line


def test_a_quiet_playbook_raises_the_threshold_and_never_the_item_rate(world):  # noqa: F811
    world(settings={"maxItemsPer10Min": 3})
    meeting = playbook_meeting(["ask_question"], Assertiveness="quiet", MaxItemsPer10Min=40)
    settings = index.meeting_settings(meeting)
    assert settings.confidence_threshold == 0.85
    assert settings.max_items_per_10_min == 3
    assert settings.playbook_types == ("ask_question", "meeting_digest")
    assert settings.allows("ask_question") and not settings.allows("risk_probe")
    assert settings.checks_from == "playbook" and settings.run_types == ("ask_question",)


def test_a_quiet_playbook_drops_what_the_deployment_threshold_would_publish(world):  # noqa: F811
    state = world(
        meeting=playbook_meeting(["ask_question"], Assertiveness="quiet"),
        answers=[answer(guidance=[ask(confidence=0.8)])],
    )
    automatic()
    assert state["published"] == []


def test_a_removed_playbook_record_without_a_skill_runs_the_default_checks(world):  # noqa: F811
    meeting = copy.deepcopy(RECORDED["meeting"])
    meeting["Playbook"] = {"Requested": "gone", "Notes": ["no longer exists"]}
    state = world(meeting=meeting, answers=[answer(guidance=[ask(), clarify()])])
    assert automatic()["published"] == 1
    assert "no playbook" in checks_block(prepared_text(state))


def test_research_only_checks_off_here_run_the_default_checks(world):  # noqa: F811
    state = world(
        meeting=playbook_meeting(["fact_check", "lookup"]),
        answers=[answer(guidance=[ask(), missing_owner()])],
    )
    assert automatic()["published"] == 2
    block = checks_block(prepared_text(state))
    assert "playbook names no guidance checks, so it runs the default checks" in block
    assert index.meeting_settings(playbook_meeting(["fact_check"])).checks_from == (
        "playbook_defaults"
    )


def test_a_playbook_of_research_checks_only_asks_for_no_guidance_items():
    settings = pure.Settings(playbook_types=("fact_check", "meeting_digest"))
    assert settings.run_types == ()
    assert "report none" in pure.checks_block(settings)
    assert not settings.allows("ask_question") and settings.allows("meeting_digest")


def test_the_run_logs_what_the_model_reported_by_type(world, caplog):  # noqa: F811
    world(answers=[answer(guidance=[ask(), missing_owner(), clarify(), ask(confidence=0.5)])])
    with caplog.at_level("INFO"):
        automatic()
    (line,) = [r.getMessage() for r in caplog.records if "Live guidance run for" in r.getMessage()]
    assert 'reported={"action_missing_owner": 1, "ask_question": 2, "clarify": 1}' in line
    assert 'below_types={"ask_question": 1}' in line and "checks_from=default" in line


# ── the status the meeting page reads ───────────────────────────────────────


def status(identity):
    return index.handler(
        {"field": "meetingGuidanceStatus", "arguments": {"CallId": CALL_ID}, "identity": identity},
        None,
    )


OWNER_IDENTITY = {"username": OWNER, "claims": {"sub": "x"}, "groups": []}


def test_the_status_waits_for_the_first_run_and_names_the_default_checks(world):  # noqa: F811
    state = world(settings={"minNewSegments": 4, "intervalSeconds": 60})
    result = status(OWNER_IDENTITY)
    assert result["Enabled"] is True and result["Available"] is True
    assert result["ChecksFrom"] == "default"
    assert result["Checks"] == list(playbook_rules.DEFAULT_GUIDANCE_CHECKS)
    assert result["LastRunAt"] is None and result["RunCount"] == 0
    assert result["MinNewSegments"] == 4 and result["IntervalSeconds"] == 60
    assert state["bedrock"].calls == []


def test_the_status_gives_the_last_run_after_one(world):  # noqa: F811
    state = world()
    automatic()
    result = status(OWNER_IDENTITY)
    assert result["RunCount"] == 1
    assert result["LastRunAt"].startswith("2027-01-15T08:00:00")
    assert len(state["bedrock"].calls) == 1


def test_the_status_names_the_playbooks_checks_and_research_checks_that_are_on(world):  # noqa: F811
    world(
        meeting=playbook_meeting(["risk_probe", "fact_check"]),
        settings={"factChecksEnabled": True},
    )
    result = status(OWNER_IDENTITY)
    assert result["ChecksFrom"] == "playbook"
    assert result["Checks"] == ["risk_probe", "fact_check"]


def test_the_status_is_refused_to_someone_the_meeting_is_not_shared_with(world):  # noqa: F811
    world()
    with pytest.raises(index.StatusError):
        status({"username": "stranger@example.com", "claims": {"sub": "y"}, "groups": []})
    with pytest.raises(index.StatusError):
        status({})


def test_an_admin_may_read_the_status(world):  # noqa: F811
    world()
    identity = {"username": "admin@example.com", "claims": {"sub": "z"}, "groups": ["Admin"]}
    assert status(identity)["CallId"] == CALL_ID


def test_a_status_read_that_fails_is_reported_in_neutral_words(world, monkeypatch):  # noqa: F811
    world()

    def broken(call_id):
        raise RuntimeError("table detail that is not for the page")

    monkeypatch.setattr(index, "read_state", broken)
    with pytest.raises(index.StatusError, match="could not be read just now"):
        status(OWNER_IDENTITY)
