# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How LMA reads a meeting's SharedWith (no AWS).

SharedWith is stored in several shapes -- a DynamoDB List (shareCall,
shareTranscriptSegment), a string set, and a comma-separated or "[a, b]" String
(older meeting rows; transcript segments and key frames, which take the
meeting's SharedWith as getCall returns it; Virtual Participant rows). Every
place that decides who may see or change a meeting reads it as a list of whole
entries.

The Python Lambdas that read SharedWith copy one function, `shared_with_entries`,
which reads it on the same rule as ``lma_access`` (the copy the REST dispatcher
and the realtime publisher share). The tests here hold the copies to one text
and check the rule. The dispatcher's ports are held to AppSync's recorded
behaviour by test_api_ops_match_appsync.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"


PY_LAYOUT = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})

# One character of each kind canonical form removes from the ends of an entry:
# a control character, the no-break, ideographic and ordinary spaces, next
# line, the byte order mark, a zero width space, and a tag character (outside
# the Basic Multilingual Plane).
LAYOUT_CHARACTERS = ["\u0001", "\u00a0", "\u3000", " ", "\u0085", "\ufeff", "\u200b", "\U000e0020"]


def _block(text: str, begin: str, end: str) -> str:
    assert text.count(begin) == 1 and text.count(end) == 1, (begin, end)
    return text[text.index(begin) : text.index(end) + len(end)]


# ── chat messages ───────────────────────────────────────────────────────────


def _type_fields(schema: str, kind: str, name: str) -> list:
    body = re.search(rf"^{kind} {name}\b[^{{]*{{(.*?)^}}", schema, re.M | re.S).group(1)
    return re.findall(r"^\s*(\w+)\s*[:(]", body, re.M)


def test_chat_messages_carry_the_person_who_asked() -> None:
    schema = SCHEMA.read_text(encoding="utf-8")
    for kind, name in (
        ("type", "SendChatMessageOutput"),
        ("input", "AddChatTokenInput"),
        ("type", "ChatToken"),
    ):
        assert "Requester" in _type_fields(schema, kind, name), name


@pytest.mark.parametrize(
    "path",
    [
        "lma-meetingassist-setup-stack/src/strands_meeting_assist_function.py",
        "lma-meetingassist-setup-stack/src/troubleshooting_agent_function.py",
        "lma-ai-stack/source/ui/src/hooks/use-strands-chat-bridge.js",
    ],
)
def test_every_chat_publisher_selects_the_requester(path: str) -> None:
    """The chat subscriptions are filtered on Requester, so every publisher
    names it."""
    text = (REPO / path).read_text(encoding="utf-8")
    field = (
        "addChatToken(input: $input)"
        if "addChatToken(input" in text
        else "sendChatMessage(input: $input)"
    )
    selection = text[text.index(field) : text.index("}", text.index(field))]
    assert "Requester" in selection.split(), path


# ── what a new Virtual Participant's message carries ────────────────────────

REPO = AI_STACK.parent
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts"}
SKIPPED_PARTS = {"node_modules", "dist", "build", ".aws-sam"}


def _create_vp_selections() -> list:
    """(path, selection set) of every createVirtualParticipant and
    joinAgainVirtualParticipant mutation the repository sends. A subscription
    message carries only the fields the mutation selected, and the
    onCreateVirtualParticipant filter reads Owner."""
    found = []
    for directory in ("lma-ai-stack/source", "lib", "lma-virtual-participant-stack", "utilities"):
        for path in (REPO / directory).rglob("*"):
            if path.suffix not in SOURCE_SUFFIXES or SKIPPED_PARTS & set(path.parts):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for match in re.finditer(
                r"(?:createVirtualParticipant|joinAgainVirtualParticipant)\(input: \$\w+\)\s*\{",
                text,
            ):
                depth, end = 1, match.end()
                while depth:
                    depth += {"{": 1, "}": -1}.get(text[end], 0)
                    end += 1
                found.append((path.relative_to(REPO).as_posix(), text[match.end() : end - 1]))
    return found


def test_every_virtual_participant_create_selects_owner_and_shared_with() -> None:
    selections = _create_vp_selections()
    paths = {path for path, _ in selections}
    for expected in (
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tools/schedule_meeting.py",
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tools/start_meeting_now.py",
        "lma-ai-stack/source/ui/src/components/virtual-participant-layout/VirtualParticipantList.jsx",
        "lma-ai-stack/source/ui/src/components/virtual-participant-layout/join-again.js",
        "lib/lma_sdk/lma_sdk/operations/virtual_participant.py",
    ):
        assert expected in paths, expected
    for path, selection in selections:
        fields = set(re.findall(r"\b\w+\b", selection))
        assert {"Owner", "SharedWith"} <= fields, path


# ── the Python Lambdas that read SharedWith ─────────────────────────────────

LAMBDA_FUNCTIONS = AI_STACK / "source" / "lambda_functions"
PYTHON_READERS = [
    "agenda_deriver/index.py",
    "aws_context_publisher/index.py",
    "live_guidance_analyzer/index.py",
    "call_cost_resolver/index.py",
    "chat_attachments_resolver/index.py",
    "list_calls_gsi_resolver/index.py",
    "mcp_analytics/tools/get_virtual_participant_status.py",
    "meeting_archive/index.py",
    "meeting_consent_resolver/index.py",
    "meeting_preparation_resolver/index.py",
    "meeting_whiteboards/index.py",
    "meeting_controls_resolver/index.py",
    "microvm_vnc_token/vp_access.py",
    "participant_meeting_resolver/index.py",
    "speaker_name_resolver/index.py",
    "strands_chat_interface/lambda_function.py",
    "summary_regenerator/index.py",
    "troubleshooting_resolver/index.py",
    "video_keyframes_resolver/index.py",
    "vnc_edge_token/vp_access.py",
]
PY_BEGIN = "# BEGIN shared_with_entries"
PY_END = "# END shared_with_entries"
LAYERS = AI_STACK / "source" / "lambda_layers"
#: The layer modules that read SharedWith: lma_access, the one copy of the access
#: rule that the REST dispatcher (lma_api) and the realtime publisher
#: (lma_realtime) share.
LAYER_READERS = ["configuration_layer/lma_access/__init__.py"]


def _python_block(rel: str) -> str:
    return _block((LAMBDA_FUNCTIONS / rel).read_text(encoding="utf-8"), PY_BEGIN, PY_END)


def _layer_block(rel: str) -> str:
    return _block((LAYERS / rel).read_text(encoding="utf-8"), PY_BEGIN, PY_END)


def _lambda_sources() -> list:
    return [
        p
        for p in LAMBDA_FUNCTIONS.rglob("*.py")
        if not p.name.startswith("test_") and not SKIPPED_PARTS & set(p.parts)
    ]


def test_each_python_reader_has_one_text() -> None:
    """Each Lambda is packaged on its own, so the rule is copied into each one
    that reads SharedWith; the copies are held to one text."""
    blocks = {rel: _python_block(rel) for rel in PYTHON_READERS}
    blocks.update({rel: _layer_block(rel) for rel in LAYER_READERS})
    first = blocks[PYTHON_READERS[0]]
    for rel, block in blocks.items():
        assert block == first, f"{rel}: shared_with_entries has drifted from {PYTHON_READERS[0]}"


def test_every_python_reader_is_listed_here() -> None:
    having = sorted(
        p.relative_to(LAMBDA_FUNCTIONS).as_posix()
        for p in _lambda_sources()
        if PY_BEGIN in p.read_text(encoding="utf-8")
    )
    assert having == sorted(PYTHON_READERS)


def test_every_layer_reader_is_listed_here() -> None:
    having = sorted(
        p.relative_to(LAYERS).as_posix()
        for p in LAYERS.rglob("*.py")
        if not p.name.startswith("test_") and PY_BEGIN in p.read_text(encoding="utf-8")
    )
    assert having == sorted(LAYER_READERS)


def test_the_layer_rule_publishes_shared_with_in_the_bracketed_form() -> None:
    """lma_access.published_shared_with: the canonical entries in "[a, b]"
    form, and a value without entries kept."""
    namespace: dict = {}
    source = (LAYERS / LAYER_READERS[0]).read_text(encoding="utf-8")
    exec(compile(source, LAYER_READERS[0], "exec"), namespace)  # noqa: S102 - the repository's own source
    published = namespace["published_shared_with"]
    assert published([OTHER_LISTED, LISTED]) == f"[{OTHER_LISTED}, {LISTED}]"
    assert published(f" {OTHER_LISTED} ,{LISTED}") == f"[{OTHER_LISTED}, {LISTED}]"
    assert published(f"[{LISTED}]") == f"[{LISTED}]"
    assert published("") == ""
    assert published(None) is None


def test_no_lambda_splits_shared_with_outside_the_shared_rule() -> None:
    """The ad hoc forms the shared rule stands in for appear nowhere else."""
    for path in _lambda_sources():
        text = path.read_text(encoding="utf-8")
        if PY_BEGIN in text:
            text = text.replace(_block(text, PY_BEGIN, PY_END), "")
        for form in ('.strip("[]")', '[1:-1].split(","', 'shared.split(",")'):
            assert form not in text, (path.relative_to(LAMBDA_FUNCTIONS).as_posix(), form)


@pytest.fixture(scope="module")
def shared_with_entries():
    namespace: dict = {}
    exec(_python_block(PYTHON_READERS[0]), namespace)  # noqa: S102 - the repository's own source
    return namespace["shared_with_entries"]


LISTED = "bob@example.com"
OTHER_LISTED = "alice@example.com"


@pytest.mark.parametrize(
    "value,expected",
    [
        ([OTHER_LISTED, LISTED], [OTHER_LISTED, LISTED]),
        ((f" {LISTED} ",), [LISTED]),
        (f"{OTHER_LISTED},{LISTED}", [OTHER_LISTED, LISTED]),
        (f"{OTHER_LISTED}, {LISTED}", [OTHER_LISTED, LISTED]),
        (f"[{OTHER_LISTED}, {LISTED}]", [OTHER_LISTED, LISTED]),
        (f"[{LISTED}]", [LISTED]),
        (LISTED, [LISTED]),
        ("", []),
        ("[]", []),
        (None, []),
        ({"S": LISTED}, []),
        ([LISTED, None, 7, ""], [LISTED]),
    ],
)
def test_the_python_rule_reads_every_stored_shape(shared_with_entries, value, expected) -> None:
    assert shared_with_entries(value) == expected


def test_the_python_rule_reads_a_string_set(shared_with_entries) -> None:
    assert sorted(shared_with_entries({OTHER_LISTED, LISTED})) == [OTHER_LISTED, LISTED]


# Values AppSync's getCall template was evaluated against, with whether the
# listed user is an entry: the Python rule agrees with it.
@pytest.mark.parametrize(
    "value,expected",
    [
        ([f"{OTHER_LISTED}, {LISTED}"], False),
        ([f"[{LISTED}]"], False),
        ([f"{LISTED}]", OTHER_LISTED], False),
        ([f"x], {LISTED}", LISTED], True),
        (f"[x], {LISTED}]", True),
        (f"{OTHER_LISTED}][{LISTED}", True),
        (f"[[{LISTED}]]", True),
    ],
)
def test_the_python_rule_never_reads_a_separator_into_an_entry(
    shared_with_entries, value, expected: bool
) -> None:
    entries = shared_with_entries(value)
    assert (LISTED in entries) is expected
    assert not any(separator in entry for entry in entries for separator in "[],")


# ── entries in canonical form ───────────────────────────────────────────────


@pytest.fixture(scope="module")
def canonical_recipient():
    namespace: dict = {}
    exec(_python_block(PYTHON_READERS[0]), namespace)  # noqa: S102 - the repository's own source
    assert namespace["RECIPIENT_LAYOUT_CATEGORIES"] == PY_LAYOUT
    return namespace["canonical_recipient"]


@pytest.mark.parametrize("char", LAYOUT_CHARACTERS)
def test_the_python_rule_reads_entries_in_canonical_form(shared_with_entries, char) -> None:
    for value in (
        [f"{char}{LISTED}"],
        [f"{LISTED}{char}{char}"],
        f"{OTHER_LISTED},{char}{LISTED}{char}",
        f"[{OTHER_LISTED}, {char}{LISTED}]",
    ):
        assert LISTED in shared_with_entries(value), ascii(value)
    assert shared_with_entries([char, f"{char}{char}"]) == []


@pytest.mark.parametrize("char", LAYOUT_CHARACTERS)
def test_an_entry_holding_a_layout_character_inside_matches_nobody(
    shared_with_entries, canonical_recipient, char
) -> None:
    entry = f"bob{char}@example.com"
    assert canonical_recipient(entry) == entry
    assert LISTED not in shared_with_entries([entry])


def test_canonical_form_keeps_every_other_character(canonical_recipient) -> None:
    for text in (LISTED, "bob\U0001f600", "\U0001f600bob", "-bob-", "a.b+c@example.com"):
        assert canonical_recipient(text) == text
