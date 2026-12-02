# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The diagram subset a whiteboard panel may hold, as the deployed API enforces it.

Creates one synthetic meeting owned by the Cognito test user (whiteboard updates
off, so no model is called), makes a Process whiteboard by hand, and writes
diagrams into its diagram panel with updateMeetingWhiteboard: a diagram in the
subset is stored, including a flowchart whose unquoted node labels hold
punctuation (which the web UI draws with its labels quoted), exactly as
written; each diagram with a node, edge or actor metadata block
(``A@{ … }``, Mermaid's picture and icon shapes among them) or a sequence
diagram's actor properties is refused, and the stored version is unchanged.

Runs whenever a Cognito test user is configured, and skips without one. About a
minute. Self-cleaning: the meeting and its whiteboard rows are removed.
"""

from __future__ import annotations

import cognito_test_user
import pytest

ACCEPTED = "flowchart TD\n  A[Start] --> B{Choice}\n  B -->|yes| C[Done]"
#: Mermaid refuses these unquoted labels as written; the API stores them as they
#: are, and only the page's drawing quotes them.
PUNCTUATED = (
    "flowchart LR\n  subgraph zone[Edge (public)]\n    gw[Gateway (draft)]\n  end\n"
    "  gw -->|HTTPS| api[Jobs API [Service: Python]]\n  api --> q{Ready: yes; no?}"
)

REFUSED = [
    ('flowchart TD\n  A@{ img: "https://example.com/a.png?q=1", label: "A" }', "metadata"),
    ("flowchart TD\n  A@{ shape: image, img: 'https://example.com/a.png' }", "metadata"),
    ('flowchart TD\n  A@{ icon: "fa:user", form: "square" }', "metadata"),
    ("flowchart TD\n  A @ { shape: rect }", "metadata"),
    ("flowchart LR\n  a e1@--> b\n  e1@{ animate: true }", "metadata"),
    ('sequenceDiagram\n  participant Alice@{ "type": "boundary" }\n  Alice->>Bob: Hi', "metadata"),
    (
        'sequenceDiagram\n  Alice->>Bob: Hi\n  properties Alice: {"icon": "https://example.com/a.png"}',
        "actor properties",
    ),
]


@pytest.fixture(scope="module")
def observed(client):
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    try:
        import pycognito  # noqa: F401
    except ImportError:
        pytest.skip("pycognito not installed (pip install -r integ-tests/requirements.txt)")

    from meeting_whiteboards_probe import (
        CREATE,
        UPDATE,
        Deployment,
        Meeting,
        Probe,
        ProbeError,
        _claims,
        _mint_tokens,
        _panels,
    )

    username, password = cognito_test_user.resolve(client.region)
    deployment = Deployment(client.stack_name, client.region)
    outputs = deployment.outputs
    pool_id = outputs.get("MCPServerUserPoolId") or outputs["CognitoUserPoolTokenIssuerUrl"].rsplit("/", 1)[-1]
    tokens = _mint_tokens(
        deployment.session.region_name, pool_id, outputs["CognitoUserPoolClientId"], username, password
    )
    owner = _claims(tokens["id"]).get("cognito:username") or username
    probe = Probe(deployment, tokens["id"])
    meeting = Meeting(deployment, owner, assisted=False)
    result: dict = {"refused": {}}
    try:
        meeting.start()
        assert meeting.wait_created(), f"meeting {meeting.call_id} was not created"
        board = probe.gql(CREATE, {"i": {"CallId": meeting.call_id, "Template": "process"}})[
            "createMeetingWhiteboard"
        ]
        panels = _panels(board)
        diagram = next(index for index, panel in enumerate(panels) if panel["Kind"] == "mermaid")

        def write(base: dict, content: str) -> dict:
            changed = _panels(base)
            changed[diagram]["Content"] = content
            return probe.gql(
                UPDATE,
                {
                    "i": {
                        "CallId": meeting.call_id,
                        "WhiteboardId": base["WhiteboardId"],
                        "BaseVersion": base["Version"],
                        "Panels": changed,
                    }
                },
            )["updateMeetingWhiteboard"]

        punctuated = write(board, PUNCTUATED)
        result["punctuated"] = punctuated["Panels"][diagram]["Content"]
        stored = write(punctuated, ACCEPTED)
        result["accepted"] = stored["Panels"][diagram]["Content"]
        for text, _ in REFUSED:
            try:
                write(stored, text)
                result["refused"][text] = None
            except ProbeError as error:
                result["refused"][text] = str(error)
        result["final_version"] = probe.gql(
            "query L($c: ID!) { listMeetingWhiteboards(CallId: $c) { Items { WhiteboardId Version } } }",
            {"c": meeting.call_id},
        )["listMeetingWhiteboards"]["Items"]
        result["stored_version"] = stored["Version"]
        result["whiteboard_id"] = stored["WhiteboardId"]
    finally:
        meeting.cleanup()
    return result


def test_a_diagram_in_the_subset_is_stored(observed) -> None:
    assert observed["accepted"] == ACCEPTED


def test_a_flowchart_with_punctuation_in_unquoted_labels_is_stored_as_written(observed) -> None:
    assert observed["punctuated"] == PUNCTUATED


@pytest.mark.parametrize("text, reason", REFUSED)
def test_a_diagram_with_metadata_or_actor_properties_is_refused(observed, text, reason) -> None:
    error = observed["refused"][text]
    assert error is not None, f"stored: {text!r}"
    assert reason in error, error


def test_a_refused_diagram_leaves_the_whiteboard_unchanged(observed) -> None:
    [board] = [item for item in observed["final_version"] if item["WhiteboardId"] == observed["whiteboard_id"]]
    assert board["Version"] == observed["stored_version"]
