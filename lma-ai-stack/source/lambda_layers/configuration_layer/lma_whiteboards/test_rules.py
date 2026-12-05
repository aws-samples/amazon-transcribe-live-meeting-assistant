# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The whiteboard rules (no AWS)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lma_whiteboards import rules  # noqa: E402

NOW = "2026-11-20T10:00:00.000Z"
LATER = "2026-11-20T10:05:00.000Z"


def board(**overrides):
    base = rules.new_whiteboard(
        whiteboard_id="wb1",
        title="Plan",
        template="decisions",
        instructions="",
        assistant_updates=True,
        panels=None,
        source=rules.SOURCE_USER,
        actor="owner@example.com",
        now=NOW,
    )
    base.update(overrides)
    return base


def panels_of(b):
    return [
        {"PanelId": p["PanelId"], "Title": p["Title"], "Kind": p["Kind"], "Content": p["Content"]}
        for p in b["Panels"]
    ]


# ── templates and creation ───────────────────────────────────────────────────


def test_a_template_whiteboard_starts_with_the_assistants_empty_panels() -> None:
    b = board()
    assert [p["Title"] for p in b["Panels"]] == ["Decisions", "Open questions", "Notes"]
    assert {p["Source"] for p in b["Panels"]} == {rules.SOURCE_ASSISTANT}
    assert b["Version"] == 1 and b["Title"] == "Plan" and b["AssistantUpdates"] is True


def test_a_whiteboard_with_no_title_takes_its_templates_label() -> None:
    b = rules.new_whiteboard(
        whiteboard_id="wb2",
        title="",
        template="process",
        instructions=None,
        assistant_updates=None,
        panels=None,
        source=rules.SOURCE_USER,
        actor="u",
        now=NOW,
    )
    assert b["Title"] == "Process diagram"
    assert b["Panels"][0]["Kind"] == rules.KIND_MERMAID


def test_panels_a_user_gives_at_creation_are_theirs_unless_handed_over() -> None:
    b = rules.new_whiteboard(
        whiteboard_id="wb3",
        title="T",
        template=None,
        instructions="",
        assistant_updates=True,
        panels=[
            {"Title": "Mine", "Kind": "markdown", "Content": "hello"},
            {"Title": "Fill", "Kind": "markdown", "Source": "assistant"},
        ],
        source=rules.SOURCE_USER,
        actor="u",
        now=NOW,
    )
    assert [p["Source"] for p in b["Panels"]] == ["user", "assistant"]
    assert len({p["PanelId"] for p in b["Panels"]}) == 2


def test_an_unknown_template_is_refused() -> None:
    with pytest.raises(rules.WhiteboardError, match="Template"):
        rules.check_template("canvas")


def test_every_template_is_valid_and_listed() -> None:
    names = [t["name"] for t in rules.template_listing()]
    assert names == list(rules.TEMPLATES)
    assert rules.DEFAULT_TEMPLATE in names
    for name in names:
        rules.new_whiteboard(
            whiteboard_id="x",
            title="",
            template=name,
            instructions="",
            assistant_updates=True,
            panels=None,
            source="user",
            actor="u",
            now=NOW,
        )


@pytest.mark.parametrize(
    "name, titles, kinds",
    [
        ("gantt", ["Plan", "Dependencies and risks", "Notes"], ["mermaid", "markdown", "markdown"]),
        (
            "architecture",
            ["Architecture", "Components", "Design decisions"],
            ["mermaid", "markdown", "markdown"],
        ),
        ("user_stories", ["Stories", "Open questions"], ["markdown", "markdown"]),
        ("raci", ["RACI", "Notes"], ["markdown", "markdown"]),
        ("risks", ["Risks", "Notes"], ["markdown", "markdown"]),
        ("decision_log", ["Decision log", "Open questions"], ["markdown", "markdown"]),
        (
            "retrospective",
            ["Went well", "To improve", "Actions"],
            ["markdown", "markdown", "markdown"],
        ),
        ("requirements", ["Requirements", "Open questions"], ["markdown", "markdown"]),
        ("gaps", ["Gaps", "Next meeting agenda"], ["markdown", "markdown"]),
        (
            "stride",
            ["Components", "Threats", "Open questions"],
            ["markdown", "markdown", "markdown"],
        ),
    ],
)
def test_each_board_type_starts_with_its_panels(name: str, titles: list, kinds: list) -> None:
    b = rules.new_whiteboard(
        whiteboard_id="x",
        title="",
        template=name,
        instructions="",
        assistant_updates=True,
        panels=None,
        source="user",
        actor="u",
        now=NOW,
    )
    assert [p["Title"] for p in b["Panels"]] == titles
    assert [p["Kind"] for p in b["Panels"]] == kinds
    assert b["Title"] == rules.TEMPLATES[name]["label"]


def test_every_template_but_blank_tells_the_assistant_how_to_keep_each_panel() -> None:
    for name, template in rules.TEMPLATES.items():
        purpose = rules.template_purpose(name)
        assert purpose.startswith(template["description"])
        if name == "blank":
            continue
        for panel in template["panels"]:
            if panel["Title"] != "Notes":
                assert panel["Title"] in template["guidance"], (name, panel["Title"])
    assert "dateFormat YYYY-MM-DD" in rules.template_purpose("gantt")
    assert "double quotes" in rules.template_purpose("architecture")
    assert "As a <role>" in rules.template_purpose("user_stories")
    assert rules.template_purpose("no-such-template") == ""


def test_the_requirements_gaps_and_threat_templates_say_how_their_ids_are_kept() -> None:
    requirements = rules.template_purpose("requirements")
    for prefix in ("FR-1", "NFR-1", "C-1", "A-1", "Withdrawn"):
        assert prefix in requirements
    gaps = rules.template_purpose("gaps")
    assert "Question to close it" in gaps and "Who must answer" in gaps
    stride = rules.template_purpose("stride")
    for category in (
        "Spoofing",
        "Tampering",
        "Repudiation",
        "Information disclosure",
        "Denial of service",
        "Elevation of privilege",
    ):
        assert category in stride
    assert "write UNKNOWN, never a control of your own" in stride


def test_every_stable_id_rule_names_a_panel_of_its_template() -> None:
    for name, template in rules.TEMPLATES.items():
        panel_ids = {p["PanelId"] for p in template["panels"]}
        for panel_id in template.get("stableIds") or {}:
            assert panel_id in panel_ids, (name, panel_id)


REQUIREMENTS = """| ID | Type | Requirement | Raised by | Status |
|---|---|---|---|---|
| FR-1 | Functional | Export as CSV | Dana | Agreed |
| NFR-1 | Non-functional | p95 under 300 ms | Sam | Proposed |
| C-1 | Constraint | Runs in the EU | Dana | Agreed |
"""


def test_a_rewrite_that_keeps_every_id_loses_none() -> None:
    after = (
        REQUIREMENTS.replace("Proposed", "Agreed")
        + "| A-1 | Assumption | SSO exists | Sam | Proposed |\n"
    )
    assert rules.stable_ids_lost("requirements", "requirements", REQUIREMENTS, after) == []


def test_a_rewrite_that_drops_or_renumbers_an_id_names_what_it_loses() -> None:
    dropped = REQUIREMENTS.replace(
        "| NFR-1 | Non-functional | p95 under 300 ms | Sam | Proposed |\n", ""
    )
    assert rules.stable_ids_lost("requirements", "requirements", REQUIREMENTS, dropped) == ["NFR-1"]
    retyped = REQUIREMENTS.replace("C-1 | Constraint", "NFR-2 | Non-functional")
    assert rules.stable_ids_lost("requirements", "requirements", REQUIREMENTS, retyped) == ["C-1"]
    assert rules.stable_ids_lost("gaps", "gaps", "| G-1 | a |\n| G-2 | b |", "| G-1 | a |") == [
        "G-2"
    ]
    assert rules.stable_ids_lost("stride", "threats", "| T-1 | x |", "| T-2 | x |") == ["T-1"]


def test_panels_and_templates_without_a_stable_id_rule_lose_nothing() -> None:
    assert rules.stable_ids_lost("requirements", "open-questions", "FR-1", "") == []
    assert rules.stable_ids_lost("decisions", "decisions", "FR-1", "") == []
    assert rules.stable_ids_lost("no-such-template", "x", "FR-1", "") == []
    # Only a row's first cell is its ID: a mention or a look-alike word is not one.
    table = "| AFR-1 | x |\n| FR-12 | Plan A-2 |\n| FR-1 | supersedes C-3 |\n| FR-1 | again |"
    assert rules.stable_ids(table, r"(?:FR|NFR|C|A)-\d+") == ["FR-12", "FR-1"]


def test_an_id_in_bold_or_in_a_row_without_its_leading_pipe_is_read() -> None:
    pattern = rules.TEMPLATES["requirements"]["stableIds"]["requirements"]
    table = "ID | Type\n--- | ---\nFR-1 | Functional\n| **NFR-2** | Non-functional |"
    assert rules.stable_ids(table, pattern) == ["FR-1", "NFR-2"]


def test_a_rewrite_that_keeps_only_a_mention_of_an_id_loses_it() -> None:
    after = REQUIREMENTS.replace("| C-1 | Constraint | Runs in the EU | Dana | Agreed |\n", "")
    after += "| A-1 | Assumption | Replaces C-1 | Sam | Proposed |\n"
    assert rules.stable_ids_lost("requirements", "requirements", REQUIREMENTS, after) == ["C-1"]


# ── limits ───────────────────────────────────────────────────────────────────


def test_a_whiteboard_holds_at_most_twelve_panels() -> None:
    with pytest.raises(rules.WhiteboardError, match="at most 12"):
        rules.panels_input([{"Title": f"P{i}"} for i in range(13)])


def test_panel_ids_are_unique() -> None:
    with pytest.raises(rules.WhiteboardError, match="once"):
        rules.panels_input([{"PanelId": "a", "Title": "A"}, {"PanelId": "a", "Title": "B"}])


def test_a_panel_needs_a_title() -> None:
    with pytest.raises(rules.WhiteboardError, match="title is required"):
        rules.panels_input([{"Title": "  "}])


def test_markdown_and_diagram_panels_have_their_own_length_limits() -> None:
    rules.check_content("markdown", "x" * 8000)
    with pytest.raises(rules.WhiteboardError, match="8000"):
        rules.check_content("markdown", "x" * 8001)
    with pytest.raises(rules.WhiteboardError, match="6000"):
        rules.check_content("mermaid", "flowchart TD\n" + "x" * 6000)


def test_a_whiteboard_is_at_most_32_kb() -> None:
    b = board()
    big = [{"PanelId": f"p{i}", "Title": f"P{i}", "Content": "é" * 4000} for i in range(5)]
    with pytest.raises(rules.WhiteboardError) as caught:
        rules.apply_change(b, source="user", actor="u", now=LATER, panels=big)
    assert caught.value.error_type == "WhiteboardTooLarge"


def test_an_unknown_kind_or_source_is_refused() -> None:
    with pytest.raises(rules.WhiteboardError, match="kind"):
        rules.panels_input([{"Title": "A", "Kind": "canvas"}])
    with pytest.raises(rules.WhiteboardError, match="Source"):
        rules.panels_input([{"Title": "A", "Source": "admin"}])


# ── the Mermaid subset ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "",
        "flowchart TD\n  A[Start] --> B{Choice}\n  B -->|yes| C\n  B <--> D",
        "graph LR\n  a --> b",
        "sequenceDiagram\n  Alice->>Bob: Hello",
        "timeline\n  title Launch\n  2026-12 : Beta",
        "mindmap\n  root((Plan))\n    Risks",
        "%% a comment first\nflowchart TD\n  a-->b",
        (
            "gantt\n  title Release 2.4\n  dateFormat YYYY-MM-DD\n  excludes weekends\n"
            "  section Backend\n  Payments API (Priya) :api, 2026-12-01, 5d\n"
            "  Load test (Sam) :load, after api, 2d\n  section Launch\n"
            "  Code freeze :milestone, freeze, 2026-12-11, 0d"
        ),
        (
            "flowchart LR\n  user([Shopper])\n  subgraph shop [Storefront]\n"
            '    web["Web app [Container: React]"]\n    api["Orders API [Service: Python]"]\n'
            "  end\n  db[(Orders DB)]\n  user -->|HTTPS| web --> api -->|SQL| db\n"
            "  style db fill:#eef,stroke:#336"
        ),
        # A label may name a URL or an import; only a style statement may not fetch one.
        'flowchart LR\n  api["Orders URL (v2)"] --> imp["@import job"]',
        "gantt\n  dateFormat YYYY-MM-DD\n  Update URL (staging) :t1, 2026-12-01, 2d",
        # A ";" inside a label does not start a statement.
        'flowchart TD\n  a["Fix; link checker"] --> b[Retry; click again]',
    ],
)
def test_diagrams_in_the_subset_are_accepted(text: str) -> None:
    rules.check_mermaid(text)


#: The integration test that stores diagrams through the API, whose diagrams the
#: server must accept as written (scripts/ci/changed_areas.py runs this file
#: when it changes).
DIAGRAM_SUBSET_INTEG_TEST = (
    Path(__file__).resolve().parents[5] / "integ-tests" / "test_whiteboard_diagram_subset.py"
)


def _integ_diagram(name: str) -> str:
    """A module-level string constant of the integration test, read without importing it."""
    import ast  # pylint: disable=import-outside-toplevel

    tree = ast.parse(DIAGRAM_SUBSET_INTEG_TEST.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{DIAGRAM_SUBSET_INTEG_TEST.name} has no {name}")


@pytest.mark.parametrize("name", ["ACCEPTED", "PUNCTUATED"])
def test_the_diagrams_the_integration_test_stores_are_accepted(name: str) -> None:
    text = _integ_diagram(name)
    assert text.startswith("flowchart")
    rules.check_mermaid(text)


@pytest.mark.parametrize(
    "text, message",
    [
        ('pie\n  "a" : 1', "must start with"),
        ("classDiagram\n  A <|-- B", "must start with"),
        ("%%{init: {'theme': 'dark'}}%%\nflowchart TD\n a-->b", "directives"),
        ("---\nconfig:\n  theme: dark\n---\nflowchart TD\n a-->b", "must start with"),
        ("flowchart TD\n  a-->b\n  click a call doThing()", "click"),
        ('flowchart TD\n  a-->b\n  click a "https://example.com"', "click"),
        ("sequenceDiagram\n  link Alice: Site @ https://example.com", "click"),
        ('flowchart TD\n  a["<img src=x>"] --> b', "HTML"),
        ('flowchart TD\n  a["javascript:void"] --> b', "HTML"),
        ('flowchart TD\n  a["JavaScript :void"] --> b', "HTML"),
        (
            "gantt\n  dateFormat YYYY-MM-DD\n  Task :t1, 2026-12-01, 3d\n  click t1 call go()",
            "click",
        ),
        ('gantt\n  Task :t1, 2026-12-01, 3d\n  click t1 href "https://example.com"', "click"),
        (
            "%%{init: {'gantt': {'barHeight': 90}}}%%\ngantt\n  Task :t1, 2026-12-01, 1d",
            "directive",
        ),
        ("flowchart TD\n  a-->b\n  style a fill:url(https://example.com/x.svg)", "fetch"),
        ("flowchart TD\n  a-->b\n  classDef c fill:URL ( x )", "fetch"),
        ("flowchart TD\n  a-->b\n  classDef c @import 'x'", "fetch"),
        ("flowchart TD\n  a-->b\n  linkStyle 0 stroke:url(#g)", "fetch"),
        ("flowchart TD\n  a-->b; style a fill:url(x)", "fetch"),
        ("flowchart TD\n  a-->b; click a call go()", "click"),
        # Outside a flowchart, brackets and quotes are not labels.
        ('sequenceDiagram\n  Alice->>Bob: "x; click Bob call go()"', "click"),
        ("timeline\n  2026 : (a; style x fill:url(y))", "fetch"),
        ("gantt\n  Task <b>bold</b> :t1, 2026-12-01, 1d", "HTML"),
    ],
)
def test_diagrams_outside_the_subset_are_refused(text: str, message: str) -> None:
    with pytest.raises(rules.WhiteboardError, match=message):
        rules.check_mermaid(text)


#: Node, edge and actor metadata in each spelling Mermaid reads, and some it does not.
METADATA_FORMS = [
    'flowchart TD\n  A@{ img: "https://example.com/a.png", label: "A" }',
    'flowchart TD\n  A@{ shape: image, img: "https://example.com/a.png?q=1" }',
    'flowchart TD\n  A@{ icon: "fa:user", form: "square" }',
    "flowchart TD\n  A@{shape:rect}",
    "flowchart TD\n  A @ { shape: rect }",
    "flowchart TD\n  A@\t{ shape: rect }",
    "graph LR\n  a --> b\n  b@{ img: 'https://example.com/b.png' }",
    "flowchart LR\n  a e1@--> b\n  e1@{ animate: true }",
    "flowchart LR\n  a --> b; c@{ img: x }",
    'flowchart LR\n  a["x"]@{ img: "y" }',
    'sequenceDiagram\n  participant Alice@{ "type": "boundary" }\n  Alice->>Bob: Hi',
    "mindmap\n  root((Plan))\n    child@{ img: x }",
    "timeline\n  2026 : a@{ img: x }",
    "gantt\n  Task :t1, 2026-12-01, 1d\n  x@{ img: y }",
    "%% a comment\nflowchart TD\n  A@{ img: x }",
]


@pytest.mark.parametrize("text", METADATA_FORMS)
def test_node_and_edge_metadata_blocks_are_refused(text: str) -> None:
    with pytest.raises(rules.WhiteboardError, match="metadata"):
        rules.check_mermaid(text)


@pytest.mark.parametrize(
    "text",
    [
        'sequenceDiagram\n  Alice->>Bob: Hi\n  properties Alice: {"icon": "https://example.com/a.png"}',
        'sequenceDiagram\n  Alice->>Bob: Hi; properties Alice: {"class": "x"}',
        "sequenceDiagram\n  PROPERTIES Bob: {}",
    ],
)
def test_sequence_diagram_actor_properties_are_refused(text: str) -> None:
    with pytest.raises(rules.WhiteboardError, match="actor properties"):
        rules.check_mermaid(text)


def test_a_flowchart_node_may_be_called_properties() -> None:
    rules.check_mermaid("flowchart TD\n  properties --> b")


def test_arrows_that_start_with_a_less_than_sign_are_not_html() -> None:
    rules.check_mermaid("flowchart LR\n  a <-- b\n  c <-.-> d\n  e <== f")


# ── a user's change ──────────────────────────────────────────────────────────


def test_a_panel_a_user_changes_becomes_theirs_and_the_version_moves_on() -> None:
    b = board()
    panels = panels_of(b)
    panels[0]["Content"] = "- Ship in March"
    change = rules.apply_change(b, source="user", actor="bob@example.com", now=LATER, panels=panels)
    assert change.changed and change.changed_panels == ["decisions"]
    stored = change.board["Panels"][0]
    assert stored["Source"] == "user" and stored["UpdatedBy"] == "bob@example.com"
    assert change.board["Panels"][1]["Source"] == "assistant"
    assert change.board["Version"] == 2 and change.board["UpdatedAt"] == LATER


def test_a_panel_resent_without_its_kind_keeps_the_kind_it_has() -> None:
    b = rules.new_whiteboard(
        whiteboard_id="k",
        title="",
        template="process",
        instructions="",
        assistant_updates=True,
        panels=None,
        source="user",
        actor="u",
        now=NOW,
    )
    panels = [
        {"PanelId": p["PanelId"], "Title": p["Title"], "Content": p["Content"]} for p in b["Panels"]
    ]
    panels[0]["Content"] = "flowchart TD\n  a-->b"
    change = rules.apply_change(b, source="user", actor="u", now=LATER, panels=panels)
    assert [p["Kind"] for p in change.board["Panels"]] == ["mermaid", "markdown"]
    # The kept kind is the one the content is checked against.
    panels[0]["Content"] = "flowchart TD\n  click a call x()"
    with pytest.raises(rules.WhiteboardError, match="click"):
        rules.apply_change(b, source="user", actor="u", now=LATER, panels=panels)
    # A new panel without a kind is Markdown.
    panels[0]["Content"] = "flowchart TD\n  a-->b"
    added = rules.apply_change(
        b, source="user", actor="u", now=LATER, panels=panels + [{"Title": "New"}]
    )
    assert added.board["Panels"][-1]["Kind"] == "markdown"


def test_a_panel_resent_without_its_content_keeps_it() -> None:
    b = board()
    b["Panels"][0].update(Source="user", Content="- The user's decision")
    # Handed to the assistant with only its id, title and source.
    panels = [
        {"PanelId": p["PanelId"], "Title": p["Title"], "Kind": p["Kind"], "Content": p["Content"]}
        for p in b["Panels"]
    ]
    panels[0] = {"PanelId": "decisions", "Title": "Decisions", "Source": "assistant"}
    change = rules.apply_change(b, source="user", actor="u", now=LATER, panels=panels)
    stored = change.board["Panels"][0]
    assert stored["Content"] == "- The user's decision" and stored["Source"] == "assistant"
    # An empty content is a change to it.
    panels[0] = {"PanelId": "decisions", "Title": "Decisions", "Content": ""}
    emptied = rules.apply_change(b, source="user", actor="u", now=LATER, panels=panels)
    assert emptied.board["Panels"][0]["Content"] == ""


def test_a_user_hands_a_panel_back_to_the_assistant() -> None:
    b = board()
    b["Panels"][0]["Source"] = "user"
    panels = panels_of(b)
    panels[0]["Source"] = "assistant"
    change = rules.apply_change(b, source="user", actor="u", now=LATER, panels=panels)
    assert change.board["Panels"][0]["Source"] == "assistant"
    assert change.changed_panels == ["decisions"]


def test_a_change_that_changes_nothing_keeps_the_version() -> None:
    b = board()
    change = rules.apply_change(
        b, source="user", actor="u", now=LATER, panels=panels_of(b), title="Plan"
    )
    assert not change.changed and change.board["Version"] == 1


def test_a_user_removes_reorders_and_adds_panels() -> None:
    b = board()
    panels = panels_of(b)
    panels = [panels[2], panels[0], {"Title": "Risks", "Content": "- Budget"}]
    change = rules.apply_change(b, source="user", actor="u", now=LATER, panels=panels)
    titles = [p["Title"] for p in change.board["Panels"]]
    assert titles == ["Notes", "Decisions", "Risks"]
    assert change.board["Panels"][2]["Source"] == "user"
    assert "open-questions" in change.changed_panels


def test_a_user_changes_the_title_instructions_and_switch() -> None:
    b = board()
    change = rules.apply_change(
        b,
        source="user",
        actor="u",
        now=LATER,
        title="Pricing",
        instructions="Track prices",
        assistant_updates=False,
    )
    assert change.changed
    assert change.board["Title"] == "Pricing"
    assert change.board["Instructions"] == "Track prices"
    assert change.board["AssistantUpdates"] is False
    assert rules.assistant_panels(change.board) == []


# ── the assistant's change ───────────────────────────────────────────────────


def test_the_assistant_rewrites_its_own_panels_and_appends_new_ones() -> None:
    b = board()
    panels = panels_of(b)
    panels[0]["Content"] = "- Use the March date"
    panels.append({"Title": "Risks", "Content": "- Supplier delay"})
    change = rules.apply_change(
        b, source="assistant", actor=rules.ASSISTANT_LABEL, now=LATER, panels=panels
    )
    assert change.board["Panels"][0]["Source"] == "assistant"
    assert change.board["Panels"][3]["Source"] == "assistant"
    assert len(change.changed_panels) == 2


def test_the_assistant_never_changes_a_panel_a_user_wrote() -> None:
    b = board()
    b["Panels"][0]["Source"] = "user"
    b["Panels"][0]["Content"] = "Mine"
    panels = panels_of(b)
    panels[0]["Content"] = "Overwritten"
    with pytest.raises(rules.WhiteboardError) as caught:
        rules.apply_change(b, source="assistant", actor="a", now=LATER, panels=panels)
    assert caught.value.error_type == "WhiteboardUserPanel"


def test_the_assistant_may_leave_a_users_panel_as_it_is() -> None:
    b = board()
    b["Panels"][0]["Source"] = "user"
    panels = panels_of(b)
    panels[1]["Content"] = "- Who signs off?"
    change = rules.apply_change(b, source="assistant", actor="a", now=LATER, panels=panels)
    assert change.changed_panels == ["open-questions"]
    assert change.board["Panels"][0]["Source"] == "user"


@pytest.mark.parametrize("edit", ["remove", "reorder", "insert", "take"])
def test_the_assistant_may_not_remove_reorder_insert_or_take_panels(edit: str) -> None:
    b = board()
    panels = panels_of(b)
    if edit == "remove":
        panels = panels[:2]
    elif edit == "reorder":
        panels = [panels[1], panels[0], panels[2]]
    elif edit == "insert":
        panels.insert(0, {"Title": "New"})
    else:
        panels[0]["Source"] = "user"
    with pytest.raises(rules.WhiteboardError) as caught:
        rules.apply_change(b, source="assistant", actor="a", now=LATER, panels=panels)
    assert caught.value.error_type == "WhiteboardUserPanel"


def test_the_assistant_changes_nothing_on_a_whiteboard_with_its_updates_off() -> None:
    b = board(AssistantUpdates=False)
    with pytest.raises(rules.WhiteboardError) as caught:
        rules.apply_change(b, source="assistant", actor="a", now=LATER, panels=panels_of(b))
    assert caught.value.error_type == "WhiteboardAssistantOff"


def test_the_assistant_changes_only_panels() -> None:
    with pytest.raises(rules.WhiteboardError):
        rules.apply_change(board(), source="assistant", actor="a", now=LATER, title="Mine")


# ── restoring a version ──────────────────────────────────────────────────────


def test_restoring_a_version_is_a_users_change_of_the_panels_it_changes() -> None:
    v1 = board()
    panels = panels_of(v1)
    panels[0]["Content"] = "- Later decision"
    v2 = rules.apply_change(v1, source="assistant", actor="a", now=LATER, panels=panels).board
    restored = rules.restore(v2, v1, actor="bob@example.com", now=LATER)
    assert restored.changed and restored.board["Version"] == 3
    assert restored.board["Panels"][0]["Content"] == ""
    assert restored.board["Panels"][0]["Source"] == "user"
    assert restored.board["Panels"][1]["Source"] == "assistant"


# ── other forms ──────────────────────────────────────────────────────────────


def test_the_markdown_form_puts_diagrams_in_mermaid_blocks() -> None:
    b = rules.new_whiteboard(
        whiteboard_id="m",
        title="Flow",
        template="process",
        instructions="",
        assistant_updates=True,
        panels=[
            {"Title": "Diagram", "Kind": "mermaid", "Content": "flowchart TD\n  a-->b"},
            {"Title": "Notes", "Content": "- one"},
        ],
        source="user",
        actor="u",
        now=NOW,
    )
    text = rules.whiteboard_markdown(b)
    assert text.startswith("# Flow\n")
    assert "```mermaid\nflowchart TD\n  a-->b\n```" in text
    assert "## Notes\n\n- one" in text


def test_the_camel_case_form_names_every_field() -> None:
    out = rules.whiteboard_output(board())
    assert set(out) == {
        "whiteboardId",
        "title",
        "template",
        "instructions",
        "assistantUpdates",
        "version",
        "createdBy",
        "createdAt",
        "updatedBy",
        "updatedAt",
        "panels",
    }
    assert set(out["panels"][0]) == {
        "panelId",
        "title",
        "kind",
        "content",
        "source",
        "updatedBy",
        "updatedAt",
    }


def test_settings_take_the_shipped_values_and_bounds() -> None:
    s = rules.Settings.from_raw({})
    assert (s.default_enabled, s.interval_seconds, s.min_new_segments, s.max_runs_per_meeting) == (
        False,
        180,
        15,
        60,
    )
    assert s.max_whiteboards == 5 and s.assistant_available
    s = rules.Settings.from_raw(
        {
            "intervalSeconds": 5,
            "maxRunsPerMeeting": 0,
            "maxWhiteboardsPerMeeting": 99,
            "defaultEnabled": "yes",
        }
    )
    assert s.interval_seconds == 60 and not s.assistant_available
    assert s.max_whiteboards == rules.HARD_MAX_WHITEBOARDS and s.default_enabled is False


def test_versions_sort_by_number() -> None:
    keys = [rules.version_key("wb", n) for n in (10, 2, 1)]
    assert sorted(keys) == [rules.version_key("wb", n) for n in (1, 2, 10)]


def test_the_architecture_templates_example_node_is_a_quoted_flowchart_label() -> None:
    """The example node in the Architecture guidance is written id["label"], the form
    Mermaid parses whatever punctuation the label holds, and is in the subset."""
    guidance = rules.TEMPLATES["architecture"]["guidance"]
    examples = re.findall(r'\b[A-Za-z_][\w-]*\["[^"]*"\]', guidance)
    assert examples == ['api["Orders API [Service: Python]"]']
    rules.check_mermaid(f"flowchart LR\n  {examples[0]} --> db")
    # No unquoted bracketed label is left in the example.
    assert not re.search(r'\w\[[^"\]]', guidance)


def test_the_architecture_templates_example_arrow_has_a_quoted_label() -> None:
    """The Architecture guidance's arrow example is an edge label between bars and in
    double quotes, -->|"…"|, which is in the subset."""
    guidance = rules.TEMPLATES["architecture"]["guidance"]
    edges = re.findall(r"-->\|[^|]*\|", guidance)
    assert edges == ['-->|"HTTPS"|']
    rules.check_mermaid(f"flowchart LR\n  web {edges[0]} api")
