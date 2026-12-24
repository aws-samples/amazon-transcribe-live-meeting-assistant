# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A Lambda function's environment holds at most 4 KB; the largest one stays clear of it.

The call event processor names many resources, and most of their names hold the
stack's name, so its environment grows with the stack name, up to the 25
characters LMA allows. ``fixtures/lambda_environment_size.json`` records, from a
deployed stack, each variable's value length and how often the value holds the
stack name. These tests hold the template to that measurement (a variable added
or removed means measuring again) and the measurement, projected to a
25-character stack name, to the limit with room to spare.

The size is counted as the variables' compact JSON (``{"KEY":"value",...}``),
which is at least what Lambda counts.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "deployment" / "lma-ai-stack.yaml"
FIXTURE = json.loads((HERE / "fixtures" / "lambda_environment_size.json").read_text())

LIMIT_BYTES = 4096
#: Room kept below the limit for small changes between measurements.
HEADROOM_BYTES = 128
LONGEST_STACK_NAME = 25


class _Loader(yaml.SafeLoader):
    pass


def _any_tag(loader, _suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_Loader.add_multi_constructor("!", _any_tag)


def _variables(function: str) -> set[str]:
    template = yaml.load(TEMPLATE.read_text(), Loader=_Loader)  # noqa: S506 - SafeLoader subclass
    common = (((template.get("Globals") or {}).get("Function") or {}).get("Environment") or {}).get(
        "Variables"
    ) or {}
    own = template["Resources"][function]["Properties"]["Environment"]["Variables"]
    # SAM merges the Globals section's variables into each function's.
    return set(common) | set(own)


def _projected(measured: dict) -> int:
    grow = LONGEST_STACK_NAME - FIXTURE["measured_stack_name_length"]
    # {"NAME":"value",...}: each name quoted, a colon, the value quoted, a comma
    # between entries, and the braces.
    body = sum(len(json.dumps(name)) + 1 + entry["length"] + 2 for name, entry in measured.items())
    commas = max(len(measured) - 1, 0)
    return 2 + body + commas + grow * sum(entry["stack_name"] for entry in measured.values())


@pytest.mark.parametrize("function", sorted(FIXTURE["functions"]))
def test_the_measurement_names_every_variable_the_template_sets(function: str) -> None:
    template, measured = _variables(function), set(FIXTURE["functions"][function])
    assert template == measured, (
        f"{function}'s environment changed (added {sorted(template - measured)}, removed "
        f"{sorted(measured - template)}): measure it again on a deployed stack"
    )


@pytest.mark.parametrize("function", sorted(FIXTURE["functions"]))
def test_the_environment_fits_at_the_longest_stack_name(function: str) -> None:
    size = _projected(FIXTURE["functions"][function])
    assert size <= LIMIT_BYTES - HEADROOM_BYTES, (
        f"{function}'s environment would be {size} bytes with a {LONGEST_STACK_NAME}-character "
        f"stack name, over {LIMIT_BYTES - HEADROOM_BYTES} (Lambda allows {LIMIT_BYTES})"
    )


def test_the_projection_counts_as_compact_json() -> None:
    measured = {"A": {"length": 3, "stack_name": 0}, "BB": {"length": 0, "stack_name": 1}}
    assert _projected(measured) == len(
        json.dumps({"A": "xyz", "BB": ""}, separators=(",", ":"))
    ) + (LONGEST_STACK_NAME - FIXTURE["measured_stack_name_length"])
