#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Applying a meeting playbook, and the options offered to choose one (no AWS).

What a caller depends on: applying a playbook makes its whiteboards with their
templates and turns on only what it names; switching to another and removing
it put back what was on before; who may apply one; a playbook whose skill was
deleted, or that names a template or check this release does not know, applies
what it can and says so; the meeting's whiteboard cap is kept; and the options
suggest a playbook from a meeting's title. The meetings table is the whiteboard
tests' fake; AppSync calls are routed back into the same function.
"""

from __future__ import annotations

import copy
import itertools
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest
import test_index as base
from test_index import BACKEND, CALL, OTHER, OWNER, SHARED, table, user  # noqa: F401 (fixture)

index = base.index
# playbooks.py imports the function's handler module by the name Lambda gives it.
sys.modules["index"] = index
import playbooks  # noqa: E402  pylint: disable=wrong-import-position
from lma_whiteboards import rules  # noqa: E402  pylint: disable=wrong-import-position

ACCOUNT = "123456789012"
ADMIN = user("admin@example.com", admin=True)
PARTICIPANT = {
    "username": "p@example.com",
    "claims": {"sub": "p", "cognito:groups": ["Participant"]},
}

SPRINT = {
    "suggestFor": ["sprint planning"],
    "whiteboards": [
        {"template": "user_stories", "title": "Sprint backlog", "instructions": "Stories."},
        {"template": "gantt", "title": "Sprint plan"},
        {"template": "risks", "title": "Risks", "assistantUpdates": False},
    ],
    "guidance": {"checks": ["action_missing_owner", "risk_probe"], "maxItemsPer10Min": 6},
    "quickActions": [{"label": "Scope vs capacity", "prompt": "Add up the estimates."}],
}
RETRO = {
    "suggestFor": ["retrospective"],
    "whiteboards": [{"template": "retrospective", "title": "Retrospective"}],
    "guidance": {"checks": ["action_missing_owner"], "assertiveness": "quiet"},
    "quickActions": [{"label": "Themes", "prompt": "Group the themes."}],
}


class Table(base.FakeTable):
    """The meetings table, with the skills table beside it and the playbook's write."""

    def __init__(self) -> None:
        super().__init__()
        self.skills: Dict[str, Dict[str, Any]] = {}

    def query(self, **kwargs: Any) -> Dict[str, Any]:
        if kwargs.get("TableName") == "skills":
            return {"Items": [self._serialized(s) for s in self.skills.values()]}
        return super().query(**kwargs)

    def get_item(self, **kwargs: Any) -> Dict[str, Any]:
        if kwargs.get("TableName") == "skills":
            skill = self.skills.get(kwargs["Key"]["SkillId"]["S"])
            return {"Item": self._serialized(skill)} if skill else {}
        return super().get_item(**kwargs)

    def update_item(self, **kwargs: Any) -> Dict[str, Any]:
        # The run's state row: the pending-playbook marker apply_at_start sets and clears.
        if kwargs["Key"]["SK"]["S"] == index.STATE_SORT_KEY:
            key = self._k(kwargs["Key"])
            expression = kwargs["UpdateExpression"]
            if expression.startswith("REMOVE"):
                if key not in self.rows:
                    base._fail()
                self.rows[key].pop("PlaybookPendingUntil", None)
            else:
                row = self.rows.setdefault(key, {"PK": key[0], "SK": key[1]})
                values = kwargs["ExpressionAttributeValues"]
                row["PlaybookPendingUntil"] = int(values[":until"]["N"])
                if ":ttl" in values:
                    row.setdefault("ExpiresAfter", int(values[":ttl"]["N"]))
            return {}
        return super().update_item(**kwargs)

    def _apply_update(self, key, expression, names, values):
        if "#pu" not in expression:
            return super()._apply_update(key, expression, names, values)
        row = self.rows[key]
        sets, _, removes = expression.partition("REMOVE ")
        sets = sets.strip()[len("SET ") :] if sets.strip() else ""
        for clause in filter(None, sets.split(", ")):
            name, value = (part.strip() for part in clause.split("="))
            row[names[name]] = index._plain(base.DES.deserialize(values[value]))
        for name in filter(None, (r.strip() for r in removes.split(","))):
            row.pop(names[name], None)
        return row


def skill(skill_id: str, playbook: Any, **extra: Any) -> Dict[str, Any]:
    return {
        "AccountId": ACCOUNT,
        "SkillId": skill_id,
        "Name": skill_id,
        "DisplayName": extra.pop("DisplayName", skill_id.replace("-", " ").capitalize()),
        "Description": "A playbook.",
        "Metadata": {"playbook": playbook} if playbook is not None else {},
        "SourceFormat": "shipped",
        **extra,
    }


@pytest.fixture
def world(table, monkeypatch):  # noqa: F811 (the fixture)
    fake = Table()
    fake.rows = table.rows
    fake.skills = {
        "sprint-planning": skill("sprint-planning", SPRINT, DisplayName="Sprint planning"),
        "retrospective": skill("retrospective", RETRO, DisplayName="Retrospective"),
        "plain-skill": skill("plain-skill", None),
    }
    monkeypatch.setattr(index, "DYNAMODB", fake)
    monkeypatch.setattr(playbooks, "SKILLS_TABLE", "skills")
    monkeypatch.setattr(playbooks, "SKILLS_ACCOUNT_ID", ACCOUNT)
    state = {
        "guidance": {"intervalSeconds": 90, "maxRunsPerMeeting": 120, "maxItemsPer10Min": 10},
        "whiteboards": {},
        "default": "",
        "graphql": [],
    }
    monkeypatch.setattr(playbooks, "guidance_settings", lambda: dict(state["guidance"]))
    monkeypatch.setattr(playbooks, "whiteboard_settings_raw", lambda: dict(state["whiteboards"]))
    monkeypatch.setattr(playbooks, "default_playbook", lambda: state["default"])
    monkeypatch.setattr(
        playbooks,
        "_price_lookup",
        lambda: (
            lambda _model: {
                "inputTokens": 1e-07,
                "outputTokens": 5e-07,
                "cacheReadInputTokens": 1e-08,
                "cacheWriteInputTokens": 1.25e-07,
            }
        ),
    )
    monkeypatch.setattr(playbooks, "_model", lambda _setting: "global.anthropic.claude-haiku-5-5")
    monkeypatch.setattr(
        index, "load_settings", lambda: rules.Settings.from_raw(state["whiteboards"])
    )

    def graphql(document: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        state["graphql"].append(document.split("(")[0])
        data = variables["input"]
        if "createMeetingWhiteboard" in document:
            return {
                "createMeetingWhiteboard": index.create_whiteboard(
                    index.caller_of({"identity": BACKEND}), data
                )
            }
        if "deleteMeetingWhiteboard" in document:
            return {
                "deleteMeetingWhiteboard": index.delete_whiteboard(
                    index.caller_of({"identity": BACKEND}), data
                )
            }
        if "applyMeetingPlaybook" in document:
            return {
                "applyMeetingPlaybook": playbooks.apply(
                    index.caller_of({"identity": BACKEND}), data
                )
            }
        raise AssertionError(document)

    monkeypatch.setattr(playbooks, "appsync_graphql", graphql)
    state["table"] = fake
    return state


def apply(identity=None, **data) -> Dict[str, Any]:
    return base.call(
        "applyMeetingPlaybook", identity or user(OWNER), input={"CallId": CALL, **data}
    )


def options(identity=None, **arguments) -> Dict[str, Any]:
    return base.call("meetingPlaybookOptions", identity or user(OWNER), **arguments)


def boards() -> List[Dict[str, Any]]:
    """The meeting's whiteboards by title (made within one millisecond, their order is the id's)."""
    return sorted(index.read_boards(CALL), key=lambda b: b["Title"])


def meeting(world) -> Dict[str, Any]:
    return world["table"].rows[(f"c#{CALL}", f"c#{CALL}")]


# ── applying ─────────────────────────────────────────────────────────────────


def test_applying_makes_its_whiteboards_and_turns_on_only_what_it_names(world) -> None:
    result = apply(SkillId="sprint-planning")
    made = boards()
    assert [(b["Title"], b["Template"], b["AssistantUpdates"]) for b in made] == [
        ("Risks", "risks", False),
        ("Sprint backlog", "user_stories", True),
        ("Sprint plan", "gantt", True),
    ]
    # The assistant's panels, so its updates fill them; and the board's instructions.
    assert all(p["Source"] == "assistant" for b in made for p in b["Panels"])
    assert made[1]["Instructions"] == "Stories."
    assert made[1]["CreatedBy"] == "Playbook: Sprint planning"
    assert result["GuidanceEnabled"] is True and result["WhiteboardsEnabled"] is True
    record = result["Playbook"]
    assert record["SkillId"] == "sprint-planning" and record["Origin"] == "chosen"
    assert record["AppliedBy"] == OWNER
    assert record["Guidance"] == {
        "Checks": ["action_missing_owner", "risk_probe"],
        "Assertiveness": "balanced",
        "MaxItemsPer10Min": 6,
    }
    assert record["QuickActions"] == [
        {"Label": "Scope vs capacity", "Prompt": "Add up the estimates."}
    ]
    assert record["Previous"] == {"GuidanceEnabled": False, "WhiteboardsEnabled": False}
    assert result["PlaybookUpdatedAt"]


def test_a_playbook_with_no_kept_whiteboards_leaves_the_whiteboard_updates_off(world) -> None:
    world["table"].skills["quiet"] = skill(
        "quiet",
        {"whiteboards": [{"template": "blank", "assistantUpdates": False}]},
    )
    result = apply(SkillId="quiet")
    assert result["WhiteboardsEnabled"] is False and result["GuidanceEnabled"] is False
    assert [b["Title"] for b in boards()] == ["Blank"]


def test_switching_keeps_what_was_on_before_the_first_and_reuses_nothing_twice(world) -> None:
    meeting(world)["GuidanceEnabled"] = True  # on before any playbook
    apply(SkillId="sprint-planning")
    switched = apply(SkillId="retrospective")
    assert switched["Playbook"]["SkillId"] == "retrospective"
    assert switched["Playbook"]["Previous"] == {
        "GuidanceEnabled": True,
        "WhiteboardsEnabled": False,
    }
    assert [b["Title"] for b in boards()] == [
        "Retrospective",
        "Risks",
        "Sprint backlog",
        "Sprint plan",
    ]
    # Back again: the boards of the same title and template are the ones it made.
    back = apply(SkillId="sprint-planning")
    assert len(boards()) == 4
    assert [b.get("Reused") for b in back["Playbook"]["Whiteboards"]] == [True, True, True]


def test_removing_puts_back_what_was_on_and_keeps_the_whiteboards(world) -> None:
    apply(SkillId="sprint-planning")
    removed = apply(SkillId=None)
    assert "Playbook" not in removed or removed["Playbook"] is None
    assert removed["GuidanceEnabled"] is False and removed["WhiteboardsEnabled"] is False
    assert removed["PlaybookUpdatedAt"]
    assert len(boards()) == 3


def test_removing_with_delete_whiteboards_deletes_only_those_nobody_wrote_on(world) -> None:
    apply(SkillId="sprint-planning")
    first = next(b for b in boards() if b["Title"] == "Sprint backlog")
    panels = [{k: p[k] for k in ("PanelId", "Title", "Kind", "Content")} for p in first["Panels"]]
    panels[0]["Content"] = "- As a technician I want offline notes"
    base.update(first, panels)
    removed = apply(SkillId="", DeleteWhiteboards=True)
    assert [b["Title"] for b in boards()] == ["Sprint backlog"]
    assert removed["GuidanceEnabled"] is False


def test_the_meetings_whiteboard_cap_is_kept_and_noted(world) -> None:
    world["whiteboards"] = {"maxWhiteboardsPerMeeting": 2}
    result = apply(SkillId="sprint-planning")
    assert len(boards()) == 2
    assert any("the most this deployment allows" in note for note in result["Playbook"]["Notes"])


def test_a_template_or_check_this_release_does_not_know_is_left_out_and_noted(world) -> None:
    world["table"].skills["odd"] = skill(
        "odd",
        {
            "whiteboards": [
                {"template": "kanban", "title": "Board"},
                {"template": "decisions", "title": "Decisions"},
            ],
            "guidance": {"checks": ["sentiment_alarm", "clarify"]},
        },
    )
    result = apply(SkillId="odd")
    assert [b["Title"] for b in boards()] == ["Decisions"]
    assert result["Playbook"]["Guidance"]["Checks"] == ["clarify"]
    notes = " ".join(result["Playbook"]["Notes"])
    assert "kanban" in notes and "sentiment_alarm" in notes


def test_research_checks_off_in_the_deployment_are_noted_not_run(world) -> None:
    world["table"].skills["arch"] = skill(
        "arch", {"guidance": {"checks": ["fact_check", "risk_probe"]}}
    )
    result = apply(SkillId="arch")
    assert result["GuidanceEnabled"] is True
    assert any("Fact checks are turned off" in n for n in result["Playbook"]["Notes"])


def test_guidance_off_for_the_deployment_is_not_turned_on(world) -> None:
    world["guidance"]["maxRunsPerMeeting"] = 0
    result = apply(SkillId="retrospective")
    assert result["GuidanceEnabled"] is False
    assert any("Live guidance is turned off" in n for n in result["Playbook"]["Notes"])


@pytest.mark.parametrize("identity", [user(OWNER), ADMIN])
def test_the_owner_and_an_admin_apply_a_playbook(world, identity) -> None:
    assert apply(identity, SkillId="retrospective")["Playbook"]["SkillId"] == "retrospective"


@pytest.mark.parametrize("identity", [user(SHARED), user(OTHER), PARTICIPANT])
def test_anyone_else_is_refused_and_nothing_changes(world, identity) -> None:
    with base.refused("Unauthorized"):
        apply(identity, SkillId="retrospective")
    assert boards() == [] and "Playbook" not in meeting(world)


def test_a_participant_is_not_offered_the_options(world) -> None:
    with base.refused("Unauthorized"):
        options(PARTICIPANT)


def test_a_skill_that_is_not_a_playbook_or_does_not_exist_is_refused(world) -> None:
    for skill_id in ("plain-skill", "nope"):
        with base.refused("BadRequest"):
            apply(SkillId=skill_id)
    assert boards() == []


def test_an_ended_meeting_takes_no_new_playbook_but_can_drop_one(world) -> None:
    apply(SkillId="retrospective")
    meeting(world)["Status"] = "ENDED"
    with base.refused("BadRequest"):
        apply(SkillId="sprint-planning")
    assert apply(SkillId=None)["GuidanceEnabled"] is False


# ── at a meeting's start ─────────────────────────────────────────────────────


def start(world, skill_id, origin="virtual-participant"):
    return index.handler(
        {
            "PlaybookApply": {
                "CallId": CALL,
                "SkillId": skill_id,
                "Origin": origin,
                "UpdatedBy": OWNER,
            }
        },
        None,
    )


def test_a_virtual_participants_playbook_is_applied_through_appsync_at_the_start(world) -> None:
    assert start(world, "sprint-planning") == {"applied": True}
    record = meeting(world)["Playbook"]
    assert record["Origin"] == "virtual-participant" and record["AppliedBy"] == OWNER
    assert len(boards()) == 3
    assert "mutation ApplyMeetingPlaybook" in world["graphql"]


def test_a_playbook_deleted_since_the_vp_was_scheduled_is_noted_and_none_applied(world) -> None:
    del world["table"].skills["sprint-planning"]
    start(world, "sprint-planning")
    record = meeting(world)["Playbook"]
    assert "SkillId" not in record and record["Requested"] == "sprint-planning"
    assert "no longer exists" in record["Notes"][0]
    assert boards() == [] and meeting(world).get("GuidanceEnabled") is not True


def test_a_playbook_chosen_on_the_page_first_is_not_replaced_by_the_default(world) -> None:
    apply(SkillId="retrospective")
    assert start(world, "sprint-planning", origin="profile-default")["applied"] is False
    assert meeting(world)["Playbook"]["SkillId"] == "retrospective"


def test_none_at_the_start_applies_nothing(world) -> None:
    assert start(world, "none")["applied"] is False
    assert "Playbook" not in meeting(world)


# ── the options ──────────────────────────────────────────────────────────────


def test_the_options_list_each_playbook_with_what_it_turns_on_and_its_cost(world) -> None:
    world["default"] = "retrospective"
    result = options(Title="Sprint 42 planning")
    by_id = {p["SkillId"]: p for p in result["Playbooks"]}
    assert set(by_id) == {"sprint-planning", "retrospective"}  # not the plain skill
    sprint = by_id["sprint-planning"]
    assert [w["templateLabel"] for w in sprint["Whiteboards"]] == [
        "User stories",
        "Project plan (Gantt chart)",
        "Risk register",
    ]
    assert [c["check"] for c in sprint["Guidance"]["checks"]] == [
        "action_missing_owner",
        "risk_probe",
    ]
    assert sprint["Estimate"]["perHourAtMost"] > 0
    assert {line["what"] for line in sprint["Estimate"]["lines"]} == {
        "Live guidance",
        "Meeting whiteboards",
    }
    assert result["Suggestions"][0]["SkillId"] == "sprint-planning"
    assert result["ProfileDefault"] == "retrospective"
    assert result["Current"] is None


def test_the_options_for_a_meeting_suggest_from_its_name_and_show_its_playbook(world) -> None:
    meeting(world)["CallId"] = "Sprint 41 retrospective - 2026-11-28-10:00:00.000"
    apply(SkillId="retrospective")
    result = options(CallId=CALL)
    assert result["Suggestions"][0]["SkillId"] == "retrospective"
    assert result["Current"]["SkillId"] == "retrospective"
    with base.refused("Unauthorized"):
        options(user(OTHER), CallId=CALL)


def test_nothing_is_suggested_without_a_match(world) -> None:
    assert options(Title="Weekly sync")["Suggestions"] == []


def test_the_apply_mutation_selects_every_field_the_meeting_page_subscribes_to() -> None:
    subscription = (
        base.HERE.parents[1] / "ui" / "src" / "graphql" / "queries" / "onUpdateCall.js"
    ).read_text(encoding="utf-8")
    selected = {
        line.strip()
        for line in subscription.splitlines()
        if line.strip() and line.strip()[0].isupper()
    }
    assert "PlaybookUpdatedAt" in selected
    assert "Playbook {" in selected
    assert sorted(f for f in selected if f not in index.SUBSCRIBED_CALL_FIELDS) == []


def test_the_delete_mutation_selects_every_field_the_whiteboards_subscribe_to() -> None:
    """So an open page sees a whiteboard a playbook deletes go (onMeetingWhiteboard)."""
    subscription = (
        base.HERE.parents[1] / "ui" / "src" / "graphql" / "queries" / "onMeetingWhiteboard.js"
    ).read_text(encoding="utf-8")
    body = subscription.split("onMeetingWhiteboard(CallId: $callId) {", 1)[1]
    selected = set(re.findall(r"\b([A-Z]\w*)\b", body))
    mutation = set(re.findall(r"\b([A-Z]\w*)\b", playbooks._DELETE_MUTATION.split("{", 2)[2]))
    assert {"Title", "Version", "Deleted"} <= selected
    assert sorted(selected - mutation) == []


def test_a_stored_record_holds_no_empty_values(world) -> None:
    apply(SkillId="retrospective")
    record = copy.deepcopy(meeting(world)["Playbook"])
    assert record["Guidance"]["Assertiveness"] == "quiet"
    assert "MaxItemsPer10Min" not in record["Guidance"]


def test_a_run_over_several_whiteboards_may_write_more_before_it_is_cut_short() -> None:
    assert index.run_max_tokens(1) == 2500
    assert index.run_max_tokens(3) == 5500  # a playbook's three whiteboards
    assert index.run_max_tokens(10) == 8000


def test_switching_to_a_playbook_that_is_gone_deletes_nothing(world) -> None:
    apply(SkillId="sprint-planning")
    with base.refused("BadRequest"):
        apply(SkillId="nope", DeleteWhiteboards=True)
    assert len(boards()) == 3
    assert meeting(world)["Playbook"]["SkillId"] == "sprint-planning"


def test_a_whiteboard_the_meeting_already_had_is_kept_when_the_playbook_goes(world) -> None:
    base.create(Title="Retrospective", Template="retrospective")
    applied = apply(SkillId="retrospective")
    assert applied["Playbook"]["Whiteboards"][0]["Reused"] is True
    apply(SkillId=None, DeleteWhiteboards=True)
    assert [b["Title"] for b in boards()] == ["Retrospective"]


def test_a_guidance_part_whose_checks_are_all_unknown_leaves_live_guidance_alone(world) -> None:
    meeting(world)["GuidanceEnabled"] = True
    world["table"].skills["odd"] = skill(
        "odd",
        {
            "guidance": {"checks": ["sentiment_alarm"]},
            "quickActions": [{"label": "a", "prompt": "b"}],
        },
    )
    applied = apply(SkillId="odd")
    assert "Guidance" not in applied["Playbook"]
    assert applied["GuidanceEnabled"] is True


def test_reapplying_the_current_playbook_keeps_its_whiteboards_its_own(world) -> None:
    apply(SkillId="retrospective")
    again = apply(SkillId="retrospective")
    assert [b.get("Reused") for b in again["Playbook"]["Whiteboards"]] == [None]
    apply(SkillId=None, DeleteWhiteboards=True)
    assert boards() == []


def test_a_playbook_whose_only_checks_are_off_here_leaves_live_guidance_alone(world) -> None:
    world["table"].skills["research"] = skill(
        "research",
        {
            "guidance": {"checks": ["fact_check", "lookup"]},
            "quickActions": [{"label": "a", "prompt": "b"}],
        },
    )
    applied = apply(SkillId="research")
    assert applied["GuidanceEnabled"] is False
    assert any("None of its checks can run" in n for n in applied["Playbook"]["Notes"])


def test_research_only_checks_off_here_record_no_guidance_part_and_leave_it_on(world) -> None:
    meeting(world)["GuidanceEnabled"] = True
    world["table"].skills["research"] = skill(
        "research",
        {"guidance": {"checks": ["fact_check"]}, "quickActions": [{"label": "a", "prompt": "b"}]},
    )
    applied = apply(SkillId="research")
    assert applied["GuidanceEnabled"] is True
    assert "Guidance" not in applied["Playbook"]


def test_a_start_apply_never_replaces_a_playbook_chosen_meanwhile(world) -> None:
    apply(SkillId="retrospective")
    backend = index.caller_of({"identity": BACKEND})
    result = playbooks.apply(
        backend, {"CallId": CALL, "SkillId": "sprint-planning", "Origin": "profile-default"}
    )
    assert result["Playbook"]["SkillId"] == "retrospective"
    assert [b["Title"] for b in boards()] == ["Retrospective"]


def test_only_the_checks_that_run_here_are_recorded(world) -> None:
    world["table"].skills["arch"] = skill(
        "arch", {"guidance": {"checks": ["fact_check", "risk_probe"]}}
    )
    applied = apply(SkillId="arch")
    assert applied["Playbook"]["Guidance"]["Checks"] == ["risk_probe"]


# ── a change based on the version the page showed ──────────────────────────


class VersionedTable(Table):
    """The playbook write's condition on the PlaybookUpdatedAt the caller saw, held."""

    before_write = None

    def update_item(self, **kwargs: Any) -> Dict[str, Any]:
        condition = kwargs.get("ConditionExpression", "")
        values = kwargs.get("ExpressionAttributeValues", {})
        row = self.rows.get(self._k(kwargs["Key"])) or {}
        if self.before_write and "#pu = :pu" in kwargs["UpdateExpression"]:
            self.before_write(row)  # pylint: disable=not-callable
        if ":expected" in values and row.get("PlaybookUpdatedAt") != values[":expected"]["S"]:
            base._fail()
        if "attribute_not_exists(#pu)" in condition and row.get("PlaybookUpdatedAt"):
            base._fail()
        if ":claimed" in values and row.get("PlaybookUpdatedAt") != values[":claimed"]["S"]:
            base._fail()
        return super().update_item(**kwargs)


@pytest.fixture
def versioned(world, monkeypatch):
    fake = VersionedTable()
    fake.rows = world["table"].rows
    fake.skills = world["table"].skills
    monkeypatch.setattr(index, "DYNAMODB", fake)
    # A version is a millisecond time: one clock tick per call, so two applies in
    # one test never share a version, however fast the machine.
    start = datetime.now(timezone.utc)
    ticks = itertools.count(1)
    monkeypatch.setattr(
        index,
        "now_iso",
        lambda: (
            (start + timedelta(milliseconds=next(ticks)))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        ),
    )
    world["table"] = fake
    return world


def test_a_change_based_on_the_current_version_is_applied(versioned) -> None:
    first = apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    switched = apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"])
    assert switched["Playbook"]["SkillId"] == "retrospective"
    assert meeting(versioned)["PlaybookUpdatedBy"] == OWNER


def test_a_change_based_on_an_earlier_version_is_refused_and_changes_nothing(versioned) -> None:
    applied = apply(identity=ADMIN, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    before = copy.deepcopy(meeting(versioned))
    made = [b["WhiteboardId"] for b in boards()]
    with pytest.raises(index.ApiError) as refused:
        # The owner's page still shows the meeting without a playbook.
        apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt="", DeleteWhiteboards=True)
    assert refused.value.error_type == "PlaybookChanged"
    message = str(refused.value)
    assert "changed by admin@example.com at " in message
    assert message.endswith("— review and apply again.")
    assert applied["PlaybookUpdatedAt"][:10] in message
    assert meeting(versioned) == before
    assert [b["WhiteboardId"] for b in boards()] == made


def test_a_removal_based_on_an_earlier_version_is_refused(versioned) -> None:
    first = apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"])
    with pytest.raises(index.ApiError) as refused:
        apply(SkillId=None, ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"])
    assert refused.value.error_type == "PlaybookChanged"
    assert meeting(versioned)["Playbook"]["SkillId"] == "retrospective"


def test_a_change_made_between_the_read_and_the_write_is_refused(versioned) -> None:
    """The write itself is conditional on the version, not only the read before it."""

    def someone_else_writes(row):
        row["PlaybookUpdatedAt"] = "2026-11-29T10:15:00.000Z"
        row["PlaybookUpdatedBy"] = "admin@example.com"

    versioned["table"].before_write = someone_else_writes
    with pytest.raises(index.ApiError) as refused:
        apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert refused.value.error_type == "PlaybookChanged"
    assert "changed by admin@example.com at 2026-11-29 10:15 UTC" in str(refused.value)
    # The whiteboards it made before the write was refused are removed again.
    assert boards() == []


def test_a_switch_refused_at_the_write_deletes_no_whiteboard(versioned) -> None:
    """DeleteWhiteboards on a switch the write refuses: the previous playbook's boards stay."""
    first = apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    before = copy.deepcopy(meeting(versioned))
    kept = sorted(b["WhiteboardId"] for b in boards())
    assert len(kept) == 3

    def someone_else_writes(row):
        row["PlaybookUpdatedAt"] = "2026-11-29T10:15:00.000Z"
        row["PlaybookUpdatedBy"] = "admin@example.com"

    versioned["table"].before_write = someone_else_writes
    with pytest.raises(index.ApiError) as refused:
        apply(
            SkillId="retrospective",
            ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"],
            DeleteWhiteboards=True,
        )
    assert refused.value.error_type == "PlaybookChanged"
    # Every board of the previous playbook is still there, and the refused
    # switch made none.
    assert sorted(b["WhiteboardId"] for b in boards()) == kept
    assert meeting(versioned)["Playbook"] == before["Playbook"]


def test_a_removal_refused_at_the_write_deletes_no_whiteboard(versioned) -> None:
    first = apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    kept = sorted(b["WhiteboardId"] for b in boards())

    def someone_else_writes(row):
        row["PlaybookUpdatedAt"] = "2026-11-29T10:15:00.000Z"

    versioned["table"].before_write = someone_else_writes
    with pytest.raises(index.ApiError) as refused:
        apply(
            SkillId=None,
            ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"],
            DeleteWhiteboards=True,
        )
    assert refused.value.error_type == "PlaybookChanged"
    assert sorted(b["WhiteboardId"] for b in boards()) == kept


def test_a_switch_that_fails_after_its_claim_puts_the_version_back(versioned, monkeypatch) -> None:
    first = apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    meeting(versioned)["PlaybookUpdatedByName"] = "Dana A."
    before = copy.deepcopy(meeting(versioned))

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("AppSync is unavailable")

    create_boards = playbooks._create_boards
    monkeypatch.setattr(playbooks, "_create_boards", unavailable)
    with pytest.raises(RuntimeError):
        apply(
            SkillId="retrospective",
            ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"],
            DeleteWhiteboards=True,
        )
    row = meeting(versioned)
    assert row["PlaybookUpdatedAt"] == before["PlaybookUpdatedAt"]
    assert row.get("PlaybookUpdatedBy") == before.get("PlaybookUpdatedBy")
    # And the name the earlier change was made under, which a refusal names.
    assert row.get("PlaybookUpdatedByName") == "Dana A."
    monkeypatch.setattr(playbooks, "_create_boards", create_boards)
    # The same page can try again.
    again = apply(
        SkillId="retrospective",
        ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"],
        DeleteWhiteboards=True,
    )
    assert again["Playbook"]["SkillId"] == "retrospective"


def test_a_claim_on_a_meeting_with_no_version_yet_is_put_back_to_none(
    versioned, monkeypatch
) -> None:
    # The backend applied the first playbook, which records no version the page saw.
    apply(identity=BACKEND, SkillId="sprint-planning", Origin="virtual-participant")
    row = meeting(versioned)
    row.pop("PlaybookUpdatedAt", None)
    row.pop("PlaybookUpdatedBy", None)
    monkeypatch.setattr(playbooks, "_create_boards", lambda *_a, **_k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt="", DeleteWhiteboards=True)
    assert "PlaybookUpdatedAt" not in meeting(versioned)
    assert "PlaybookUpdatedBy" not in meeting(versioned)


def test_a_switch_based_on_the_current_version_deletes_and_replaces_the_whiteboards(
    versioned,
) -> None:
    versioned["whiteboards"] = {"maxWhiteboardsPerMeeting": 3}
    first = apply(SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    switched = apply(
        SkillId="retrospective",
        ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"],
        DeleteWhiteboards=True,
    )
    assert switched["Playbook"]["SkillId"] == "retrospective"
    assert [b["Title"] for b in boards()] == ["Retrospective"]
    assert switched["Playbook"]["Shortfalls"] == []
    assert switched["PlaybookUpdatedAt"] != first["PlaybookUpdatedAt"]
    # A page still showing the first version is refused.
    with pytest.raises(index.ApiError) as refused:
        apply(
            SkillId=None,
            ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"],
            DeleteWhiteboards=True,
        )
    assert refused.value.error_type == "PlaybookChanged"
    assert [b["Title"] for b in boards()] == ["Retrospective"]


def test_a_change_that_names_no_version_is_not_held_to_one(versioned) -> None:
    apply(SkillId="sprint-planning")
    assert apply(SkillId="retrospective")["Playbook"]["SkillId"] == "retrospective"


def test_the_backend_is_not_held_to_a_version(versioned) -> None:
    result = apply(
        identity=BACKEND,
        SkillId="retrospective",
        Origin="virtual-participant",
        ExpectedPlaybookUpdatedAt="2000-01-01T00:00:00.000Z",
    )
    assert result["Playbook"]["SkillId"] == "retrospective"


# ── reporting what could not be made ───────────────────────────────────────


def test_a_playbook_applied_in_full_has_no_shortfalls(world) -> None:
    result = apply(SkillId="sprint-planning")
    assert result["Playbook"]["Shortfalls"] == []


def test_a_whiteboard_over_the_cap_is_a_shortfall(world) -> None:
    world["whiteboards"] = {"maxWhiteboardsPerMeeting": 2}
    result = apply(SkillId="sprint-planning")
    assert len(result["Playbook"]["Shortfalls"]) == 1
    assert result["Playbook"]["Shortfalls"][0].endswith("was not made")


def test_a_switch_that_deletes_the_previous_whiteboards_has_room_for_its_own(world) -> None:
    """Three boards of one playbook and a cap of three: the switch deletes them first."""
    world["whiteboards"] = {"maxWhiteboardsPerMeeting": 3}
    apply(SkillId="sprint-planning")
    switched = apply(SkillId="retrospective", DeleteWhiteboards=True)
    assert [b["Title"] for b in boards()] == ["Retrospective"]
    assert switched["Playbook"]["Shortfalls"] == []


def test_research_checks_off_in_the_deployment_are_shortfalls(world) -> None:
    world["table"].skills["arch"] = skill(
        "arch", {"guidance": {"checks": ["fact_check", "risk_probe"]}}
    )
    result = apply(SkillId="arch")
    assert result["Playbook"]["Shortfalls"] == ["fact checks do not run"]


# ── who changed it, and what an apply would not make ─────────────────────────


def _names(world, address: str, display: str, subject: str) -> None:
    world["table"].rows[(f"pmc#{address}", "account-names")] = {
        "PK": f"pmc#{address}",
        "SK": "account-names",
        "DisplayName": display,
        "Subject": subject,
    }


def test_a_change_records_the_display_name_of_the_account_that_made_it(versioned) -> None:
    _names(versioned, "admin@example.com", "Dana Admin", "admin@example.com")
    apply(identity=ADMIN, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert meeting(versioned)["PlaybookUpdatedBy"] == "admin@example.com"
    assert meeting(versioned)["PlaybookUpdatedByName"] == "Dana Admin"
    with pytest.raises(index.ApiError) as refused:
        apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt="")
    assert "changed by Dana Admin at " in str(refused.value)
    assert "admin@example.com" not in str(refused.value)


def test_names_kept_for_another_account_at_the_address_are_not_used(versioned) -> None:
    _names(versioned, "admin@example.com", "Someone Else", "an-older-account")
    apply(identity=ADMIN, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert "PlaybookUpdatedByName" not in meeting(versioned)
    with pytest.raises(index.ApiError) as refused:
        apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt="")
    assert "changed by admin@example.com at " in str(refused.value)


def test_a_later_change_by_someone_without_a_name_removes_the_earlier_name(versioned) -> None:
    _names(versioned, "admin@example.com", "Dana Admin", "admin@example.com")
    first = apply(identity=ADMIN, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt=first["PlaybookUpdatedAt"])
    assert meeting(versioned)["PlaybookUpdatedBy"] == OWNER
    assert "PlaybookUpdatedByName" not in meeting(versioned)


def test_the_account_names_read_asks_for_two_attributes_only(versioned, monkeypatch) -> None:
    seen: List[Dict[str, Any]] = []
    original = versioned["table"].get_item

    def get_item(**kwargs):
        if kwargs["Key"].get("PK", {}).get("S", "").startswith("pmc#"):
            seen.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(versioned["table"], "get_item", get_item)
    apply(identity=ADMIN, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert len(seen) == 1
    assert seen[0]["Key"]["SK"]["S"] == "account-names"
    assert set(seen[0]["ExpressionAttributeNames"].values()) == {"DisplayName", "Subject"}


def test_the_options_name_the_last_change(versioned) -> None:
    assert options(CallId=CALL)["LastChange"] is None
    _names(versioned, "admin@example.com", "Dana Admin", "admin@example.com")
    applied = apply(identity=ADMIN, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert options(CallId=CALL)["LastChange"] == {
        "At": applied["PlaybookUpdatedAt"],
        "By": "Dana Admin",
    }


def test_the_options_list_the_whiteboards_an_apply_would_not_make(world) -> None:
    world["whiteboards"] = {"maxWhiteboardsPerMeeting": 4}
    apply(SkillId="sprint-planning")
    listed = {p["SkillId"]: p for p in options(CallId=CALL)["Playbooks"]}
    # Three made; the retrospective's one board fits as the fourth.
    assert listed["retrospective"]["WhiteboardsNotMade"] == []
    world["whiteboards"] = {"maxWhiteboardsPerMeeting": 3}
    listed = {p["SkillId"]: p for p in options(CallId=CALL)["Playbooks"]}
    assert listed["retrospective"]["WhiteboardsNotMade"] == ["Retrospective"]
    # Switching with deletion removes the three untouched boards first.
    assert listed["retrospective"]["WhiteboardsNotMadeOnSwitch"] == []
    # Reapplying the current one reuses its boards.
    assert listed["sprint-planning"]["WhiteboardsNotMade"] == []


def test_boards_not_made_counts_as_an_apply_does() -> None:
    planned = [
        {"title": "A", "template": "risks"},
        {"title": "B", "template": "risks"},
        {"title": "C", "template": "gantt"},
    ]
    existing = [{"WhiteboardId": "1", "Title": "A", "Template": "risks"}, {"WhiteboardId": "2"}]
    assert playbooks.boards_not_made(planned, existing, 3) == ["C"]
    assert playbooks.boards_not_made(planned, existing, 5) == []
    # The reused one is gone when it is removed first, and then has to be made.
    assert playbooks.boards_not_made(planned, existing, 3, frozenset({"1"})) == ["C"]
    assert playbooks.boards_not_made(planned, existing, 2, frozenset({"1", "2"})) == ["C"]


def test_without_kept_names_the_tokens_pool_name_is_used(versioned) -> None:
    named = {"username": "admin@example.com", "claims": {**ADMIN["claims"], "name": "Dana A."}}
    apply(identity=named, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert meeting(versioned)["PlaybookUpdatedByName"] == "Dana A."


def test_a_pool_name_the_name_rules_refuse_is_not_used(versioned) -> None:
    named = {"username": "admin@example.com", "claims": {**ADMIN["claims"], "name": "<b>Dana</b>"}}
    apply(identity=named, SkillId="sprint-planning", ExpectedPlaybookUpdatedAt="")
    assert "PlaybookUpdatedByName" not in meeting(versioned)


# ── the assistant's default whiteboard ───────────────────────────────────────


def default_board() -> Dict[str, Any]:
    """The default whiteboard as a run of the assistant makes it (ensure_default_board)."""
    return base.call(
        "createMeetingWhiteboard",
        BACKEND,
        input={
            "CallId": CALL,
            "Template": rules.DEFAULT_TEMPLATE,
            "Source": rules.SOURCE_ASSISTANT,
            "UpdatedBy": rules.ASSISTANT_LABEL,
        },
    )


def test_applying_a_playbook_removes_the_untouched_default_whiteboard(world) -> None:
    default_board()
    apply(SkillId="sprint-planning")
    assert [b["Title"] for b in boards()] == ["Risks", "Sprint backlog", "Sprint plan"]


def test_a_playbook_applied_at_the_start_removes_the_untouched_default_whiteboard(world) -> None:
    default_board()
    assert start(world, "sprint-planning", origin="profile-default") == {"applied": True}
    assert [b["Title"] for b in boards()] == ["Risks", "Sprint backlog", "Sprint plan"]


def test_a_default_whiteboard_someone_wrote_on_is_kept(world) -> None:
    board = default_board()
    panels = base.panels_of(board)
    panels[0]["Content"] = "- Ship on Friday"
    base.update(board, panels)
    apply(SkillId="retrospective")
    assert [b["Title"] for b in boards()] == ["Decisions and open questions", "Retrospective"]


def test_a_default_whiteboard_renamed_or_made_by_a_person_is_kept(world) -> None:
    renamed = default_board()
    base.update(renamed, base.panels_of(renamed), Title="Launch decisions")
    base.create(Template=rules.DEFAULT_TEMPLATE)  # a person's own, of the same template
    apply(SkillId="retrospective")
    assert [b["Title"] for b in boards()] == [
        "Decisions and open questions",
        "Launch decisions",
        "Retrospective",
    ]


def test_a_playbook_that_makes_no_whiteboards_keeps_the_default_whiteboard(world) -> None:
    world["table"].skills["checks-only"] = skill(
        "checks-only", {"guidance": {"checks": ["action_missing_owner"]}}
    )
    default_board()
    apply(SkillId="checks-only")
    assert [b["Title"] for b in boards()] == ["Decisions and open questions"]


def test_a_playbook_that_reuses_the_default_whiteboard_keeps_it(world) -> None:
    world["table"].skills["decisions"] = skill(
        "decisions",
        {"whiteboards": [{"template": "decisions", "title": "Decisions and open questions"}]},
    )
    board = default_board()
    applied = apply(SkillId="decisions")
    assert [b["WhiteboardId"] for b in boards()] == [board["WhiteboardId"]]
    assert applied["Playbook"]["Whiteboards"][0]["Reused"] is True


def test_a_start_apply_marks_the_playbook_pending_while_it_is_applied(world, monkeypatch) -> None:
    seen: List[Any] = []
    graphql = playbooks.appsync_graphql

    def watching(document: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        if "applyMeetingPlaybook" in document:
            row = world["table"].rows.get((f"wb#{CALL}", index.STATE_SORT_KEY)) or {}
            seen.append(row.get("PlaybookPendingUntil"))
        return graphql(document, variables)

    monkeypatch.setattr(playbooks, "appsync_graphql", watching)
    assert start(world, "sprint-planning")["applied"] is True
    assert seen and seen[0] > 0
    # Cleared afterwards, so a later run makes the default if the meeting has no whiteboard.
    row = world["table"].rows[(f"wb#{CALL}", index.STATE_SORT_KEY)]
    assert "PlaybookPendingUntil" not in row and row["ExpiresAfter"]


def test_a_start_apply_that_fails_clears_the_pending_mark(world, monkeypatch) -> None:
    def failing(document: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        raise playbooks.NotificationError("unavailable", "ServiceUnavailable")

    monkeypatch.setattr(playbooks, "appsync_graphql", failing)
    assert start(world, "sprint-planning")["applied"] is False
    row = world["table"].rows[(f"wb#{CALL}", index.STATE_SORT_KEY)]
    assert "PlaybookPendingUntil" not in row


def test_the_options_count_the_default_whiteboard_an_apply_replaces(world) -> None:
    world["whiteboards"] = {"maxWhiteboardsPerMeeting": 3}
    default_board()
    listed = {p["SkillId"]: p for p in options(CallId=CALL)["Playbooks"]}
    # The default goes before the playbook's three are made, so all three fit.
    assert listed["sprint-planning"]["WhiteboardsNotMade"] == []
    assert listed["sprint-planning"]["WhiteboardsNotMadeOnSwitch"] == []
    # The dialog names the whiteboard the apply deletes.
    assert listed["sprint-planning"]["WhiteboardsReplaced"] == ["Decisions and open questions"]
    apply(SkillId="sprint-planning")
    assert len(boards()) == 3
    listed = {p["SkillId"]: p for p in options(CallId=CALL)["Playbooks"]}
    assert listed["retrospective"]["WhiteboardsReplaced"] == []


def test_a_change_refused_at_its_claim_deletes_no_default_whiteboard(versioned) -> None:
    """Changed by someone between the read and the first write: the default stays."""
    board = default_board()

    def someone_else_writes(row):
        row["PlaybookUpdatedAt"] = "2026-11-29T10:15:00.000Z"
        row["PlaybookUpdatedBy"] = "admin@example.com"

    versioned["table"].before_write = someone_else_writes
    with pytest.raises(index.ApiError) as refused:
        apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt="")
    assert refused.value.error_type == "PlaybookChanged"
    assert [b["WhiteboardId"] for b in boards()] == [board["WhiteboardId"]]


def test_a_change_based_on_the_current_version_replaces_the_default_whiteboard(versioned) -> None:
    default_board()
    applied = apply(SkillId="retrospective", ExpectedPlaybookUpdatedAt="")
    assert applied["Playbook"]["SkillId"] == "retrospective"
    assert [b["Title"] for b in boards()] == ["Retrospective"]
