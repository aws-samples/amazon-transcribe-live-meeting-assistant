# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The next best question check (next_question.py, docs/live-guidance.md#the-next-best-question).

A playbook that names ``next_best_question`` gets at most one card a run: the
question, the person it is for when the meeting names them, why now, the cost of
asking, the confidence and other wordings. A stock question, a question with no
question in it, and one asked or dismissed before are never published; a newer
card withdraws the one before it, and an answered one is withdrawn. Uses the
recorded meeting and fakes of test_index.py.
"""

from __future__ import annotations

import copy

from test_index import RECORDED, answer, ask, automatic, index, later, name_of, world  # noqa: F401

pure = index.pure
nq = index.next_question
playbook_rules = index.playbook_rules


def nbq_meeting(checks=("next_best_question", "ask_question"), **guidance):
    meeting = copy.deepcopy(RECORDED["meeting"])
    meeting["Playbook"] = {
        "SkillId": "customer-discovery",
        "Guidance": {"Checks": list(checks), **guidance},
    }
    return meeting


def nbq(**fields):
    entry = {
        "type": "next_best_question",
        "subject": "migration date",
        "itemId": None,
        "segments": [name_of("seg-10")],
        "title": "Pin down the migration date",
        "body": "",
        "question": "Lee, which date in February can your team start our migration?",
        "askWho": "Lee",
        "whyNow": "The March deadline depends on it and the meeting moved on.",
        "cost": "Pressing now may sound like doubt about their team.",
        "alternatives": [
            "Can you commit to a start date for the migration today?",
            "What would it take to start the migration in January?",
        ],
        "severity": "suggestion",
        "confidence": 0.85,
    }
    entry.update(fields)
    return entry


def published_questions(state):
    return [p for p in state["published"] if p["type"] == "next_best_question"]


# ── the card ──────────────────────────────────────────────────────────────────


def test_a_card_names_the_question_the_person_why_now_the_cost_and_other_wordings(world):  # noqa: F811
    state = world(meeting=nbq_meeting(), answers=[answer(guidance=[nbq()])])
    assert automatic()["published"] == 1
    (card,) = published_questions(state)
    assert card["dedup_key"] == "next_best_question:topic:migration-date"
    assert card["body"].splitlines()[0] == (
        "**Ask Lee:** Lee, which date in February can your team start our migration?"
    )
    assert "**Why now:** The March deadline depends on it" in card["body"]
    assert "**Cost of asking:** Pressing now may sound like doubt" in card["body"]
    assert "**Confidence:** 0.85" in card["body"]
    assert "**Or:** “Can you commit to a start date" in card["body"]
    assert "“What would it take to start the migration in January?”" in card["body"]
    assert len(card["body"]) <= pure.MAX_BODY_CHARS
    copy_action = next(a for a in card["actions"] if a["label"] == "Copy question")
    assert copy_action["payload"]["text"].startswith("Lee, which date in February")


def test_a_card_about_a_checklist_item_can_be_marked_covered_and_is_withdrawn_once_covered(world):  # noqa: F811
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(guidance=[nbq(itemId="q-budget-owner", subject="budget owner")]),
            answer(
                checklist=[
                    {
                        "itemId": "q-budget-owner",
                        "status": "covered",
                        "confidence": 0.9,
                        "evidence": [{"segment": "S1", "quote": "More on the renewal"}],
                    }
                ]
            ),
        ],
    )
    automatic()
    (card,) = published_questions(state)
    assert {"Mark covered", "Copy question"} <= {a["label"] for a in card["actions"]}
    later(state, segments=12)
    automatic()
    withdrawn = [p for p in state["published"] if p.get("expires_at") is not None]
    assert [p["dedup_key"] for p in withdrawn] == ["next_best_question:checklist:q-budget-owner"]


def test_a_person_the_meeting_does_not_name_is_left_off_the_card(world):  # noqa: F811
    state = world(meeting=nbq_meeting(), answers=[answer(guidance=[nbq(askWho="Priya Raman")])])
    automatic()
    (card,) = published_questions(state)
    assert card["body"].startswith("**Ask:** Lee, which date")


def test_a_person_the_meeting_context_names_is_kept():
    assert nq.addressee("the operations lead", ["Dana", "Lee"], "the operations lead approves") == (
        "the operations lead"
    )
    assert nq.addressee("Dana Whitfield", ["Dana", "Lee"], "") == "Dana Whitfield"
    assert nq.addressee("the CFO", ["Dana", "Lee"], "pricing was discussed") == ""
    assert nq.addressee("", ["Dana"], "Dana") == ""


# ── what is never published ───────────────────────────────────────────────────


def test_stock_questions_that_fit_any_meeting_are_dropped():
    for question in (
        "Any questions?",
        "Are there any other concerns?",
        "What does everyone think?",
        "So, what are the next steps?",
        "Does that make sense to everyone?",
        "Anything else?",
        "Is everyone aligned?",
        "Thoughts?",
    ):
        assert nq.is_stock(question), question
    for question in (
        "Who in operations signs off on the renewal budget?",
        "Lee, which date in February can your team start our migration?",
        "Are the extended support hours Eastern or Pacific time?",
    ):
        assert not nq.is_stock(question), question


def test_a_stock_question_or_one_without_a_question_is_not_published(world, caplog):  # noqa: F811
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(guidance=[nbq(question="Any other questions?"), nbq(question="", subject="x")])
        ],
    )
    with caplog.at_level("INFO"):
        assert automatic()["published"] == 0
    assert published_questions(state) == []
    line = next(r.getMessage() for r in caplog.records if "Live guidance run for" in r.getMessage())
    assert '"no_question": 1' in line and '"stock_question": 1' in line


def test_at_most_one_is_published_a_run_the_most_confident(world):  # noqa: F811
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(
                guidance=[
                    nbq(),
                    nbq(
                        subject="support hours time zone",
                        question="Are the extended support hours Eastern or Pacific time?",
                        confidence=0.9,
                    ),
                ]
            )
        ],
    )
    assert automatic()["published"] == 1
    (card,) = published_questions(state)
    assert card["dedup_key"] == "next_best_question:topic:support-hours-time-zone"


def test_an_ask_question_asking_the_same_as_the_next_best_question_is_not_published_twice(world):  # noqa: F811
    same = ask(
        itemId=None,
        subject="migration start",
        question="Which date in February can your team start our migration, Lee?",
    )
    state = world(meeting=nbq_meeting(), answers=[answer(guidance=[nbq(), same, ask()])])
    assert automatic()["published"] == 2
    assert sorted(p["dedup_key"] for p in state["published"]) == [
        "ask_question:checklist:q-budget-owner",
        "next_best_question:topic:migration-date",
    ]


def test_below_the_playbooks_threshold_nothing_is_published(world):  # noqa: F811
    state = world(
        meeting=nbq_meeting(Assertiveness="quiet"), answers=[answer(guidance=[nbq(confidence=0.8)])]
    )
    assert automatic()["published"] == 0
    assert published_questions(state) == []


def test_a_meeting_whose_playbook_does_not_name_it_gets_none_and_no_extra_fields(world):  # noqa: F811
    state = world(meeting=nbq_meeting(checks=("ask_question",)), answers=[answer(guidance=[nbq()])])
    automatic()
    assert published_questions(state) == []
    (call,) = state["bedrock"].calls
    schema = call["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]
    assert "askWho" not in schema["properties"]["guidance"]["items"]["properties"]
    assert nq.ANSWERED_FIELD not in schema["properties"]
    assert "next_best_question:" not in call["messages"][0]["content"][0]["text"]


def test_it_is_not_a_default_check():
    assert "next_best_question" not in playbook_rules.DEFAULT_GUIDANCE_CHECKS
    assert "next_best_question" in playbook_rules.GUIDANCE_CHECKS
    assert "next_best_question" not in pure.Settings().run_types


def test_a_playbook_meeting_is_told_what_it_looks_for_and_given_its_fields(world):  # noqa: F811
    state = world(meeting=nbq_meeting(), answers=[answer()])
    automatic()
    (call,) = state["bedrock"].calls
    prepared = call["messages"][0]["content"][0]["text"]
    block = prepared.split("<guidance_checks>", 1)[1].split("</guidance_checks>", 1)[0]
    assert "- next_best_question: the single question" in block
    assert "At most one next_best_question a run" in block
    schema = call["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]
    item = schema["properties"]["guidance"]["items"]["properties"]
    assert {"askWho", "whyNow", "cost", "alternatives"} <= set(item)
    assert "next_best_question" in item["type"]["enum"]
    assert schema["properties"][nq.ANSWERED_FIELD]["type"] == "array"


# ── never twice ───────────────────────────────────────────────────────────────


def test_a_newer_question_withdraws_the_one_before_and_an_old_one_is_not_put_again(world):  # noqa: F811
    hours = nbq(
        subject="support hours time zone",
        question="Lee, are the extended support hours Eastern or Pacific time?",
        segments=[name_of("seg-08")],
    )
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(guidance=[nbq()]),
            answer(guidance=[hours]),
            answer(guidance=[nbq(subject="migration start")]),
        ],
    )
    automatic()
    later(state)
    assert automatic()["published"] == 1
    withdrawn = [p["dedup_key"] for p in state["published"] if p.get("expires_at") is not None]
    assert withdrawn == ["next_best_question:topic:migration-date"]
    # The first question, under another subject, is not put again.
    later(state)
    assert automatic()["published"] == 0
    (third_call,) = state["bedrock"].calls[2:]
    shown = third_call["messages"][0]["content"][-1]["text"]
    assert "type=next_best_question (asked earlier: do not suggest it again)" in shown
    assert "type=next_best_question (shown now)" in shown


def test_the_same_question_again_does_not_churn_the_card(world):  # noqa: F811
    state = world(
        meeting=nbq_meeting(),
        answers=[answer(guidance=[nbq()]), answer(guidance=[nbq(confidence=0.9)])],
    )
    automatic()
    later(state)
    assert automatic()["published"] == 0
    assert len(published_questions(state)) == 1


def test_a_dismissed_question_is_named_to_the_run_and_never_put_again(world):  # noqa: F811
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(guidance=[nbq()]),
            answer(
                guidance=[
                    nbq(
                        subject="february start",
                        question="Can your team start our migration in February, Lee?",
                    )
                ]
            ),
        ],
    )
    automatic()
    # The meeting's owner dismissed the card (their view row on the meeting's partition).
    state["dynamo"].notes.append(
        {"PK": "nt#demo-renewal", "SK": "u#dana@example.com", "Dismissed": ["n1"]}
    )
    later(state)
    assert automatic()["published"] == 0
    second = state["bedrock"].calls[1]["messages"][0]["content"][-1]["text"]
    assert "(dismissed by a user: suggest nothing like it)" in second
    assert "migration" in second.split("dismissed by a user", 1)[1].splitlines()[0]


def test_a_question_the_meeting_answered_is_withdrawn(world):  # noqa: F811
    state = world(
        meeting=nbq_meeting(),
        answers=[answer(guidance=[nbq()]), {**answer(), nq.ANSWERED_FIELD: ["Migration date"]}],
    )
    automatic()
    later(state)
    automatic()
    withdrawn = [p["dedup_key"] for p in state["published"] if p.get("expires_at") is not None]
    assert withdrawn == ["next_best_question:topic:migration-date"]


def test_the_final_pass_puts_no_question_once_the_meeting_has_ended():
    assert "next_best_question" in pure.NOT_AFTER_MEETING_TYPES


# ── the pieces ────────────────────────────────────────────────────────────────


def test_other_wordings_are_at_most_two_and_differ_from_the_question():
    question = "Who signs off on the budget?"
    assert nq.alternatives(
        ["Who signs off on the budget?", "Who approves it?", "who approves it?", "Is it ops?", "x"],
        question,
    ) == [
        "Who approves it?",
        "Is it ops?",
    ]
    assert nq.alternatives("not a list", question) == []


def test_a_long_card_loses_the_other_wordings_before_anything_else():
    text = nq.body(
        "Q" * nq.MAX_QUESTION_CHARS,
        "L" * nq.MAX_ADDRESSEE_CHARS,
        "W" * nq.MAX_WHY_CHARS,
        "C" * nq.MAX_COST_CHARS,
        0.8,
        ["A" * 100, "B" * 100],
        pure.MAX_BODY_CHARS,
    )
    assert len(text) <= pure.MAX_BODY_CHARS and "…" not in text
    assert text.endswith("**Confidence:** 0.80")
    short = nq.body("Q?", "", "", "", 0.8, ["A" * 100, "B" * 100], pure.MAX_BODY_CHARS)
    assert short.endswith("**Or:** “" + "A" * 100 + "” · “" + "B" * 100 + "”")


def test_questions_are_similar_by_their_content_words():
    assert nq.similar(
        "Lee, which date in February can your team start our migration?",
        "Can your team start our migration in February, Lee?",
    )
    assert not nq.similar(
        "Lee, which date in February can your team start our migration?",
        "Who in operations signs off on the renewal budget?",
    )


def test_what_the_model_wrote_is_inert_on_the_card(world):  # noqa: F811
    question = "Lee, can you **confirm** the [start date](https://example.com/x) today?"
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(
                guidance=[
                    nbq(question=question, whyNow="See https://example.com/y for <b>details</b>.")
                ]
            )
        ],
    )
    automatic()
    (card,) = published_questions(state)
    first = card["body"].splitlines()[0]
    assert first == "**Ask Lee:** Lee, can you \\*\\*confirm\\*\\* the start date today?"
    assert "https://" not in card["body"] and "\\<b\\>details\\</b\\>" in card["body"]
    copy_action = next(a for a in card["actions"] if a["label"] == "Copy question")
    assert copy_action["payload"]["text"] == question


def test_a_question_given_as_the_title_or_body_is_taken_from_there():
    assert nq.question_of({"question": "", "title": "Who signs off on the budget?"}) == (
        "Who signs off on the budget?"
    )
    assert nq.question_of({"title": "Budget owner", "body": "Who signs off on it?"}) == (
        "Who signs off on it?"
    )
    assert nq.question_of({"title": "Budget owner", "body": "Ask. Who? Why?"}) == ""


def test_a_repeated_question_does_not_hide_a_fresh_one_of_the_same_run(world):  # noqa: F811
    hours = nbq(
        subject="support hours time zone",
        question="Lee, are the extended support hours Eastern or Pacific time?",
        confidence=0.8,
    )
    state = world(
        meeting=nbq_meeting(),
        answers=[
            answer(guidance=[nbq()]),
            answer(guidance=[nbq(subject="migration start", confidence=0.95), hours]),
        ],
    )
    automatic()
    later(state)
    assert automatic()["published"] == 1
    shown = [p["dedup_key"] for p in published_questions(state) if p.get("expires_at") is None]
    assert shown[-1] == "next_best_question:topic:support-hours-time-zone"


def test_a_part_full_of_markdown_characters_still_fits_its_limit():
    text = nq.body(
        "*" * nq.MAX_QUESTION_CHARS,
        "Lee",
        "_" * nq.MAX_WHY_CHARS,
        "#" * nq.MAX_COST_CHARS,
        0.8,
        [],
        600,
    )
    assert len(text) <= 600 and text.endswith("**Confidence:** 0.80")
