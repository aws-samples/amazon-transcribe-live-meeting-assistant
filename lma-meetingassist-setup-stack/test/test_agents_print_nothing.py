# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every Strands Agent these functions build passes callback_handler=None.

Without it the SDK's default handler prints each streamed answer to stdout,
and so to the function's CloudWatch log, which records identifiers, sizes and
outcomes rather than meeting content at INFO (docs/cloudformation-parameters.md, LogLevel).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
SOURCES = sorted(SRC.rglob("*.py"))


def _agent_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "Agent")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "Agent")
        )
    ]


def test_the_sources_build_agents() -> None:
    assert sum(len(_agent_calls(p)) for p in SOURCES) >= 3


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_every_agent_is_built_without_the_printing_callback(path: Path) -> None:
    for call in _agent_calls(path):
        handler = next((k for k in call.keywords if k.arg == "callback_handler"), None)
        assert handler is not None, f"{path.name}:{call.lineno} builds an Agent without callback_handler=None"
        assert isinstance(handler.value, ast.Constant) and handler.value.value is None, (
            f"{path.name}:{call.lineno}"
        )
