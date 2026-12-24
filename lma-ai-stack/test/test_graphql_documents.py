# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every GraphQL document the repository sends selects one root field.

The REST dispatcher (``lma_api.dispatcher``) serves one root field per request
(``POST /op/<field>``). The clients, which still call AppSync, are to keep
their ``graphql(query, variables)`` call shape when they move to it and read
the root field and its arguments from the document, so a document must hold one
operation selecting one root field, without an alias, a directive or a
fragment at the root. ``scripts/api/graphql_documents.py`` finds every document
in the tracked Python, JavaScript, TypeScript, Swift and C# sources (unit test
files excluded: they quote fragments to assert on and send nothing), and this
test holds each to the rule.

``KNOWN_EXCEPTIONS`` lists the documents that do not yet follow it, each with
why. It must stay exact: an entry for a document that now follows the rule, or
that is gone, fails too, so the list only shrinks.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "api"))

import graphql_documents  # noqa: E402

#: (path, operation name) -> why the document does not select one root field.
KNOWN_EXCEPTIONS = {
    (
        "lma-ai-stack/source/ui/src/components/call-panel/MeetingAssistantPanel.jsx",
        "GetChatButtonConfig",
    ): "reads the default and the custom button configuration under two aliases; "
    "split into two requests when the UI moves to the REST client",
    (
        "lma-ai-stack/source/ui/src/hooks/use-strands-chat-bridge.js",
        "GetChatButtonConfig",
    ): "the same two-alias read as MeetingAssistantPanel.jsx",
    (
        "lma-ai-stack/source/ui/src/graphql/queries/userManagementQueries.js",
        "ListInvitableMeetings",
    ): "reads the Virtual Participants and the recent meetings in one request; "
    "split into two when the UI moves to the REST client",
    (
        "integ-tests/test_ci_plumbing.py",
        "Q",
    ): "a sample document for the operation-name parser's own test, aliased on purpose",
    (
        "lma-ai-stack/source/lambda_functions/meeting_whiteboards/playbooks.py",
        "ApplyMeetingPlaybook",
    ): "the head of a document the module completes with the selected Call fields",
}

DOCUMENTS = graphql_documents.documents()


def _problems() -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = {}
    for document in DOCUMENTS:
        problems = graphql_documents.root_problems(document.text)
        if problems:
            found.setdefault((document.path, document.name), []).extend(problems)
    return found


PROBLEMS = _problems()


def test_documents_were_found_in_every_client() -> None:
    """Guards the extractor: each client that sends GraphQL has documents."""
    assert len(DOCUMENTS) >= 400, len(DOCUMENTS)
    prefixes = {
        "lma-ai-stack/source/ui/",
        "lma-ai-stack/source/lambda_functions/",
        "lma-ai-stack/source/lambda_layers/",
        "lma-meetingassist-setup-stack/",
        "lma-virtual-participant-stack/backend/",
        "lma-websocket-transcriber-stack/",
        "lib/lma_sdk/",
        "integ-tests/",
        "lma-browser-extension-stack/src/",
        "lma-desktop-capture-app-stack/source/macos/",
        "lma-desktop-capture-app-stack/source/windows/",
        "utilities/",
    }
    for prefix in prefixes:
        assert any(d.path.startswith(prefix) for d in DOCUMENTS), prefix


def test_no_new_document_breaks_the_rule() -> None:
    new = sorted(set(PROBLEMS) - set(KNOWN_EXCEPTIONS))
    assert not new, "\n".join(f"{p} ({n}): {'; '.join(PROBLEMS[(p, n)])}" for p, n in new)


def test_the_known_exceptions_are_exact() -> None:
    stale = sorted(set(KNOWN_EXCEPTIONS) - set(PROBLEMS))
    assert not stale, f"these documents now follow the rule or are gone; remove them: {stale}"


@pytest.mark.parametrize(
    "text,problem",
    [
        ("query Q { a { x } b { y } }", "selects 2 root fields"),
        ("query Q { first: a { x } }", "aliases root field a as first"),
        ("query Q { ...F } fragment F on Query { a }", "spreads a fragment at the root"),
        ("query Q { a @include(if: true) { x } }", "puts directive @include on the root field"),
        ("query A { a } query B { b }", "holds 2 operations"),
    ],
)
def test_the_rule_refuses_each_shape_a_rest_request_cannot_carry(text: str, problem: str) -> None:
    assert problem in graphql_documents.root_problems(text)


@pytest.mark.parametrize(
    "text",
    [
        "mutation M($input: I!) { updateCall(input: $input) { CallId Owner } }",
        "subscription S($c: ID!) { onUpdateCall(CallId: $c) { CallId } }",
        # A root field named at run time, and its selection interpolated.
        f"mutation C($input: I!) {{ {graphql_documents.PLACEHOLDER}(input: $input) "
        f"{graphql_documents.PLACEHOLDER} }}",
        'query Q { getCall(CallId: "%s") { %s } }',
    ],
)
def test_the_rule_accepts_one_root_field(text: str) -> None:
    assert graphql_documents.root_problems(text) == []


def test_concatenated_and_formatted_python_strings_are_read_whole(tmp_path) -> None:
    source = (
        'FIELDS = "CallId Owner"\n'
        'A = ("mutation A($i: I!) {"\n'
        '     " updateA(input: $i) {" + FIELDS + "} }")\n'
        'B = f"query B {{ getB {{ {FIELDS} }} }}"\n'
        'C = "query C { getC { %s } }" % FIELDS\n'
        'D = "query D {{ getD {{ {} }} }}".format(FIELDS)\n'
    )
    texts = sorted(text for _, text in graphql_documents._python_strings(source))
    parsed = [t for t in texts if graphql_documents._is_document(t)]
    assert len(parsed) == 4
    for text in parsed:
        assert graphql_documents.root_problems(text) == [], text


def test_concatenated_js_strings_are_read_whole() -> None:
    source = (
        "const M =\n  'mutation ReopenMeeting($input: I!) { ' +\n"
        "  'reopenMeeting(input: $input) { CallId } }';\n"
        "const N = `query N { ${field}(CallId: $c) ${SELECTION} }`;\n"
    )
    texts = [text for _, text in graphql_documents._js_strings(source)]
    documents = [t for t in texts if graphql_documents._is_document(t)]
    assert len(documents) == 2
    for text in documents:
        assert graphql_documents.root_problems(text) == [], text
