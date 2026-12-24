# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The copies of the LMA API clients are one client.

The WebSocket transcriber and the Virtual Participant each build their own
image and share no source, so each carries a copy of ``lma-api.ts`` (and of its
test). The SDK is installed on its own, so it carries a copy of the
configuration layer's GraphQL document reader. This test keeps each set of
copies identical, so a change to one copy fails here until every copy has it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

COPIES = {
    "lma-api.ts": [
        REPO / "lma-websocket-transcriber-stack" / "source" / "app" / "src" / "lma-api.ts",
        REPO / "lma-virtual-participant-stack" / "backend" / "src" / "lma-api.ts",
    ],
    "lma-api.test.ts": [
        REPO / "lma-websocket-transcriber-stack" / "source" / "app" / "src" / "lma-api.test.ts",
        REPO / "lma-virtual-participant-stack" / "backend" / "src" / "lma-api.test.ts",
    ],
    "graphql document reader": [
        REPO
        / "lma-ai-stack"
        / "source"
        / "lambda_layers"
        / "configuration_layer"
        / "lma_api_client"
        / "document.py",
        REPO / "lib" / "lma_sdk" / "lma_sdk" / "_core" / "graphql_document.py",
    ],
}


@pytest.mark.parametrize("name", sorted(COPIES))
def test_copies_are_identical(name):
    first, *others = COPIES[name]
    expected = first.read_text(encoding="utf-8")
    for other in others:
        assert other.read_text(encoding="utf-8") == expected, (
            f"{other.relative_to(REPO)} differs from {first.relative_to(REPO)}: "
            "copy the change to every copy"
        )


def test_each_typescript_copy_names_the_other():
    for path in COPIES["lma-api.ts"]:
        text = path.read_text(encoding="utf-8")
        for copy in COPIES["lma-api.ts"]:
            assert str(copy.relative_to(REPO)) in text
