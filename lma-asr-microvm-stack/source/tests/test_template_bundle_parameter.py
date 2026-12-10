# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The ASR stack's AsrModelBundle parameter agrees with the bundle catalog."""

import json
import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
CATALOG = json.loads((SOURCE / "catalog.json").read_text())
TEMPLATE = (SOURCE.parent / "template.yaml").read_text()


def _model_bundle_parameter() -> str:
    match = re.search(r"\n  AsrModelBundle:\n(?P<body>(?:    .*\n|\n)+?)(?=\n  \S)", TEMPLATE)
    assert match, "no AsrModelBundle parameter in lma-asr-microvm-stack/template.yaml"
    return match.group("body")


def test_the_parameter_allows_exactly_the_catalogs_bundles() -> None:
    allowed = re.findall(r"^      - (\S+)$", _model_bundle_parameter(), flags=re.M)
    assert sorted(allowed) == sorted(b["id"] for b in CATALOG["bundles"])


def test_the_parameter_description_names_the_catalogs_default_bundle() -> None:
    match = re.search(
        r"^    Description: >-\n(?P<text>(?:      .*\n)+)", _model_bundle_parameter(), flags=re.M
    )
    assert match, "the parameter has no folded Description"
    description = " ".join(match.group("text").split())
    assert CATALOG["defaultBundleId"] in description
