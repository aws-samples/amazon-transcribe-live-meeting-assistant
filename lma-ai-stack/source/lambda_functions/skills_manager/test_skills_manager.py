#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Skills Manager resolver, against an in-memory table (no AWS calls)."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("SKILLS_TABLE", "skills")
os.environ.setdefault("AWS_ACCOUNT_ID", "111122223333")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

sys.path.insert(0, str(Path(__file__).parent))

with mock.patch("boto3.resource"):
    import index  # noqa: E402

ADMIN = {"claims": {"cognito:groups": ["Admin"], "email": "admin@example.com"}}
USER = {"claims": {"cognito:groups": [], "email": "user@example.com"}}
IAM = {"userArn": "the-signing-principal"}

SKILL = {
    "Name": "launch-review",
    "DisplayName": "Launch review",
    "Description": "Review a launch plan against the checklist.",
    "Instructions": "# Launch review\n\nRead reference/checklist.md and compare.",
    "Files": [{"Path": "reference/checklist.md", "Content": "- Pricing\n"}],
    "Metadata": json.dumps({"trigger": "review the launch"}),
}


class _Table:
    """The DynamoDB table calls the resolver makes, on a dict."""

    def __init__(self):
        self.items: dict = {}

    def query(self, **kwargs):
        account = kwargs["ExpressionAttributeValues"][":account"]
        items = [dict(v) for (a, _), v in sorted(self.items.items()) if a == account]
        if "ProjectionExpression" in kwargs:
            aliases = kwargs["ExpressionAttributeNames"]
            kept = {aliases[a.strip()] for a in kwargs["ProjectionExpression"].split(",")}
            assert "Instructions" not in kept and "Files" not in kept
            items = [{k: v for k, v in i.items() if k in kept} for i in items]
        return {"Items": items}

    def get_item(self, Key):
        item = self.items.get((Key["AccountId"], Key["SkillId"]))
        return {"Item": dict(item)} if item else {}

    def _check(self, key, condition):
        exists = key in self.items
        if (condition == "attribute_not_exists(SkillId)" and exists) or (
            condition == "attribute_exists(SkillId)" and not exists
        ):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "op")

    def put_item(self, Item, ConditionExpression):
        key = (Item["AccountId"], Item["SkillId"])
        self._check(key, ConditionExpression)
        self.items[key] = dict(Item)

    def delete_item(self, Key, ConditionExpression):
        key = (Key["AccountId"], Key["SkillId"])
        self._check(key, ConditionExpression)
        del self.items[key]


@pytest.fixture
def table(monkeypatch):
    fake = _Table()
    monkeypatch.setattr(index, "DYNAMODB", mock.Mock(Table=lambda _name: fake))
    monkeypatch.setattr(index, "SKILLS_TABLE", "skills")
    monkeypatch.setattr(index, "ACCOUNT_ID", "111122223333")
    return fake


def call(field, identity=ADMIN, **arguments):
    return index.handler(
        {"info": {"fieldName": field}, "identity": identity, "arguments": arguments}, None
    )


# ── who may call what ──────────────────────────────────────────────────────

WRITES = [
    ("createSkill", {"input": SKILL}),
    ("updateSkill", {"skillId": "launch-review", "input": SKILL}),
    ("deleteSkill", {"skillId": "launch-review"}),
    ("importSkill", {"fileName": "SKILL.md", "content": "x"}),
    ("importSkillLibrary", {"library": "{}"}),
    ("exportSkillLibrary", {}),
]


@pytest.mark.parametrize("field,arguments", WRITES, ids=[w[0] for w in WRITES])
def test_a_signed_in_user_outside_the_admin_group_cannot_write(table, field, arguments):
    with pytest.raises(Exception, match="Unauthorized"):
        call(field, USER, **arguments)
    assert table.items == {}


@pytest.mark.parametrize("identity", [ADMIN, IAM], ids=["admin", "iam"])
def test_an_admin_and_an_iam_caller_can_create(table, identity):
    result = call("createSkill", identity, input=SKILL)
    assert result["Success"] is True, result
    stored = table.items[("111122223333", "launch-review")]
    assert stored["CreatedBy"] == ("admin@example.com" if identity is ADMIN else IAM["userArn"])


def test_every_signed_in_user_can_read(table):
    call("createSkill", input=SKILL)
    assert [s["Name"] for s in call("listSkills", USER)] == ["launch-review"]
    assert call("getSkill", USER, skillId="launch-review")["Instructions"] == SKILL["Instructions"]
    assert call("exportSkill", USER, skillId="launch-review")["fileName"] == "SKILL.md"


def test_a_user_pool_token_with_a_user_arn_is_not_taken_for_an_iam_caller(table):
    with pytest.raises(Exception, match="Unauthorized"):
        call("createSkill", {**USER, "userArn": "a-signing-principal"}, input=SKILL)


def test_an_unknown_field_is_refused(table):
    with pytest.raises(Exception, match="Unauthorized"):
        call("dropTable")


# ── CRUD ───────────────────────────────────────────────────────────────────


def test_create_stores_the_skill_with_who_and_when(table):
    result = call("createSkill", input=SKILL)
    assert result["SkillId"] == "launch-review"
    skill = result["Skill"]
    assert skill["Files"] == [
        {"Path": "reference/checklist.md", "Content": "- Pricing\n", "Size": 10}
    ]
    assert skill["Metadata"] == {"trigger": "review the launch"}
    assert skill["CreatedAt"] == skill["UpdatedAt"]
    assert skill["SourceFormat"] == "manual"


def test_the_list_leaves_out_instructions_and_file_contents(table):
    call("createSkill", input=SKILL)
    (listed,) = call("listSkills")
    assert "Instructions" not in listed
    assert listed["Files"] == [{"Path": "reference/checklist.md", "Size": 10}]


def test_a_second_skill_of_the_same_name_is_refused(table):
    call("createSkill", input=SKILL)
    result = call("createSkill", input=SKILL)
    assert result["Success"] is False and "already exists" in result["Message"]


def test_a_create_naming_a_script_is_refused_and_stores_nothing(table):
    bad = {**SKILL, "Files": [{"Path": "run.sh", "Content": "echo"}]}
    result = call("createSkill", input=bad)
    assert result["Success"] is False and "only text and Markdown" in result["Message"]
    assert table.items == {}


def test_update_keeps_the_id_and_creation_and_records_the_editor(table):
    call("createSkill", input=SKILL)
    result = call(
        "updateSkill", IAM, skillId="launch-review", input={**SKILL, "Name": "launch-check"}
    )
    assert result["Success"] is True, result
    stored = table.items[("111122223333", "launch-review")]
    assert stored["Name"] == "launch-check"
    assert stored["CreatedBy"] == "admin@example.com"
    assert stored["UpdatedBy"] == IAM["userArn"]


def test_update_of_a_missing_skill_or_to_a_taken_name_is_refused(table):
    assert call("updateSkill", skillId="nope", input=SKILL)["Message"] == "Skill not found"
    call("createSkill", input=SKILL)
    call("createSkill", input={**SKILL, "Name": "other"})
    result = call("updateSkill", skillId="other", input=SKILL)
    assert result["Success"] is False and "Another skill" in result["Message"]


def test_an_update_of_a_skill_deleted_meanwhile_reports_it_missing(table, monkeypatch):
    call("createSkill", input=SKILL)
    original = table.put_item

    def deleted_first(Item, ConditionExpression):
        table.items.pop((Item["AccountId"], Item["SkillId"]), None)
        return original(Item=Item, ConditionExpression=ConditionExpression)

    monkeypatch.setattr(table, "put_item", deleted_first)
    result = call("updateSkill", skillId="launch-review", input=SKILL)
    assert result["Success"] is False and result["Message"] == "Skill not found"


def test_delete_removes_the_skill_and_reports_a_missing_one(table):
    call("createSkill", input=SKILL)
    assert call("deleteSkill", skillId="launch-review")["Success"] is True
    assert table.items == {}
    assert call("deleteSkill", skillId="launch-review")["Message"] == "Skill not found"


def test_create_stops_at_the_skill_limit(table, monkeypatch):
    monkeypatch.setattr(index.skill_formats, "MAX_SKILLS", 1)
    call("createSkill", input=SKILL)
    result = call("createSkill", input={**SKILL, "Name": "second"})
    assert result["Success"] is False and "At most 1" in result["Message"]


# ── single-skill import and export ─────────────────────────────────────────


def _zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return base64.b64encode(buffer.getvalue()).decode()


SKILL_MD = "---\nname: launch-review\ndescription: Review a launch.\n---\n\nCheck it.\n"


def test_a_zip_import_stores_the_skill_and_reports_what_it_left_out(table):
    content = _zip(
        {
            "launch-review/SKILL.md": SKILL_MD,
            "launch-review/notes.md": "n",
            "launch-review/scripts/run.py": "print(1)",
        }
    )
    result = call("importSkill", fileName="launch-review.zip", content=content, encoding="base64")
    assert result["Success"] is True, result
    assert result["Action"] == "created"
    assert [s["Path"] for s in result["Skipped"]] == ["scripts/run.py"]
    assert "1 file left out" in result["Message"]
    stored = table.items[("111122223333", "launch-review")]
    assert [f["Path"] for f in stored["Files"]] == ["notes.md"]
    assert stored["SourceFormat"] == "agent-skills"


def test_an_import_over_an_existing_name_needs_replace(table):
    call("importSkill", fileName="SKILL.md", content=SKILL_MD)
    refused = call("importSkill", fileName="SKILL.md", content=SKILL_MD)
    assert refused["Success"] is False and "replace" in refused["Message"]
    replaced = call("importSkill", fileName="SKILL.md", content=SKILL_MD, overwrite=True)
    assert replaced["Action"] == "updated" and replaced["SkillId"] == "launch-review"


def test_an_import_of_bad_base64_or_a_bad_file_fails_cleanly(table):
    assert (
        "base64"
        in call("importSkill", fileName="a.zip", content="%%%", encoding="base64")["Message"]
    )
    assert call("importSkill", fileName="a.md", content="no front matter")["Success"] is False
    assert table.items == {}


def test_export_as_skill_md_and_as_zip(table):
    call("createSkill", input=SKILL)
    md = call("exportSkill", skillId="launch-review", format="skill-md")
    assert md["encoding"] == "utf-8" and md["content"].startswith("---\nname: launch-review")
    packed = call("exportSkill", skillId="launch-review", format="zip")
    assert packed["fileName"] == "launch-review.zip" and packed["encoding"] == "base64"
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(packed["content"]))) as archive:
        assert "launch-review/reference/checklist.md" in archive.namelist()
    with pytest.raises(ValueError):
        call("exportSkill", skillId="launch-review", format="tar")
    with pytest.raises(ValueError):
        call("exportSkill", skillId="missing")


@pytest.mark.parametrize(
    "skill_id, message",
    [("", "skillId is required"), (None, "skillId is required"), ("x" * 81, "Skill not found")]
    + [("Launch Review", "Skill not found"), ("../launch-review", "Skill not found")],
)
def test_an_export_rejects_a_skill_id_no_skill_can_have_before_reading(table, skill_id, message):
    with mock.patch.object(table, "get_item", side_effect=AssertionError("read")):
        with pytest.raises(ValueError, match=f"^{message}$"):
            call("exportSkill", skillId=skill_id)


def test_an_export_that_cannot_read_the_skill_returns_a_fixed_message(table):
    refused = ClientError(
        {"Error": {"Code": "ValidationException", "Message": "key detail"}}, "GetItem"
    )
    with mock.patch.object(table, "get_item", side_effect=refused):
        with pytest.raises(ValueError) as failed:
            call("exportSkill", skillId="launch-review")
    assert str(failed.value) == "The skill could not be read. Try again."


# ── the library ────────────────────────────────────────────────────────────


def test_a_library_round_trip_updates_every_skill_and_changes_none(table):
    call("createSkill", input=SKILL)
    call("createSkill", input={**SKILL, "Name": "second", "Files": []})
    before = call("exportSkillLibrary", IAM)
    stored = {k: dict(v) for k, v in table.items.items()}
    result = call("importSkillLibrary", IAM, library=json.dumps(before))
    assert result["Success"] is True
    assert {(s["Name"], s["Action"]) for s in result["Skills"]} == {
        ("launch-review", "unchanged"),
        ("second", "unchanged"),
    }
    after = call("exportSkillLibrary", IAM)
    assert after["skills"] == before["skills"]
    # Not written at all: the source and audit fields are those of before.
    assert table.items == stored


def test_a_library_entry_that_differs_updates_its_skill(table):
    call("createSkill", input=SKILL)
    document = call("exportSkillLibrary")
    document["skills"][0]["description"] = "A new description."
    result = call("importSkillLibrary", IAM, library=json.dumps(document))
    assert [s["Action"] for s in result["Skills"]] == ["updated"]
    stored = table.items[("111122223333", "launch-review")]
    assert stored["Description"] == "A new description."
    assert stored["UpdatedBy"] == IAM["userArn"] and stored["SourceFormat"] == "library"


def test_the_library_export_keeps_non_ascii_text(table):
    call("createSkill", input={**SKILL, "Instructions": "Résumé — 会议纪要"})
    (entry,) = call("exportSkillLibrary")["skills"]
    assert entry["instructions"] == "Résumé — 会议纪要"


def test_a_create_that_loses_a_race_for_its_id_says_the_name_is_taken(table, monkeypatch):
    original = table.put_item

    def racing(Item, ConditionExpression):
        table.items[(Item["AccountId"], Item["SkillId"])] = {"SkillId": Item["SkillId"]}
        return original(Item=Item, ConditionExpression=ConditionExpression)

    monkeypatch.setattr(table, "put_item", racing)
    result = call("createSkill", input=SKILL)
    assert result == {
        "SkillId": None,
        "Success": False,
        "Message": "A skill named launch-review already exists.",
        "Skill": None,
    }


def test_a_library_import_into_another_deployment_creates_the_skills(table):
    call("createSkill", input=SKILL)
    document = call("exportSkillLibrary")
    table.items.clear()
    result = call("importSkillLibrary", library=document)
    assert [(s["SkillId"], s["Action"]) for s in result["Skills"]] == [("launch-review", "created")]
    assert table.items[("111122223333", "launch-review")]["SourceFormat"] == "library"


def _audit_lines(caplog):
    prefix = "admin action: "
    return [
        json.loads(r.getMessage()[len(prefix) :])
        for r in caplog.records
        if r.getMessage().startswith(prefix)
    ]


@pytest.fixture
def audited(monkeypatch, caplog):
    monkeypatch.setattr(index, "EVENT_SOURCING_TABLE", "events")
    monkeypatch.setattr(index, "MEETING_RECORD_EXPIRATION_DAYS", 1.0)
    caplog.set_level("INFO")
    return caplog


def test_each_change_to_a_skill_is_logged_and_kept_naming_who_made_it(table, audited, audit_table):
    call("createSkill", input=SKILL)
    call("updateSkill", IAM, skillId="launch-review", input={**SKILL, "Description": "New."})
    call("deleteSkill", skillId="launch-review")

    lines = _audit_lines(audited)
    assert [(line["Action"], line["Actor"], line["Target"]) for line in lines] == [
        ("skill.create", "admin@example.com", "launch-review"),
        ("skill.update", "the-signing-principal", "launch-review"),
        ("skill.delete", "admin@example.com", "launch-review"),
    ]
    # The update names whom it replaced as UpdatedBy, which the skill alone no longer shows.
    assert lines[1]["Details"]["PreviousUpdatedBy"] == "admin@example.com"
    assert [put["Item"]["Action"]["S"] for put in audit_table.items] == [
        "skill.create",
        "skill.update",
        "skill.delete",
    ]
    assert all("ExpiresAfter" in put["Item"] for put in audit_table.items)
    # No skill text in the log or the entries.
    assert SKILL["Instructions"] not in json.dumps(lines) + json.dumps(audit_table.items)


def test_imports_record_each_skill_they_store_and_not_those_they_leave(table, audited):
    call("createSkill", input=SKILL)
    document = call("exportSkillLibrary")
    document["skills"][0]["description"] = "A new description."
    audited.clear()
    call("importSkillLibrary", IAM, library=json.dumps(document))
    call("importSkillLibrary", IAM, library=json.dumps(document))  # unchanged the second time

    assert [(line["Action"], line["Target"]) for line in _audit_lines(audited)] == [
        ("skill.import_update", "launch-review")
    ]


def test_a_refused_change_to_a_skill_records_nothing(table, audited, audit_table):
    call("deleteSkill", skillId="missing")
    call("createSkill", input={**SKILL, "Name": ""})
    assert _audit_lines(audited) == [] and audit_table.items == []


def test_a_library_that_is_not_one_is_refused(table):
    result = call("importSkillLibrary", library=json.dumps({"kind": "lma-mcp-server-library"}))
    assert result == {
        "Success": False,
        "Message": "The file is not a skill library (kind 'lma-skill-library').",
        "Skills": [],
    }
