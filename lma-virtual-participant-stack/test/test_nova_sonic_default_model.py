# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every place that names the voice assistant's default model names the same one.

The shipped Nova Sonic settings (the configuration seeder's
``NovaSonicConfig.json``) are the source of the default Model ID. The same ID is
also written out as a fallback in the VP template's ``NovaModelId`` parameter, the
VP backend's settings loader and its environment fallback, the local test script
and the legacy Nova Sonic config upload function. Usage is metered and priced under
``bedrock/<model id>``, so a fallback left on another model records usage under a
key the shipped price table may not price.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
VP = ROOT / "lma-virtual-participant-stack"
SHIPPED = (
    ROOT / "lma-ai-stack/source/lambda_functions/configuration_seeder/defaults/NovaSonicConfig.json"
)


class _Loader(yaml.SafeLoader):
    """Safe loader that reads CloudFormation's short-form tags as plain values."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _shipped_model_id() -> str:
    return json.loads(SHIPPED.read_text(encoding="utf-8"))["modelId"]


def _one(pattern: str, path: Path) -> str:
    matches = re.findall(pattern, path.read_text(encoding="utf-8"))
    assert len(matches) == 1, f"{path.relative_to(ROOT)}: expected one match for {pattern!r}"
    return matches[0]


def test_vp_template_parameter_defaults_to_the_shipped_model() -> None:
    template = yaml.load((VP / "template.yaml").read_text(encoding="utf-8"), Loader=_Loader)
    assert template["Parameters"]["NovaModelId"]["Default"] == _shipped_model_id()


def test_vp_backend_fallbacks_name_the_shipped_model() -> None:
    src = VP / "backend/src"
    loader = _one(r"modelId:\s*'([^']+)'", src / "nova-sonic-config-loader.ts")
    env = _one(r"process\.env\.NOVA_MODEL_ID \|\| '([^']+)'", src / "voice-assistant.ts")
    script = _one(r"NOVA_MODEL_ID=\$\{NOVA_MODEL_ID:-([^}]+)\}", VP / "backend/local-test.sh")
    assert {loader, env, script} == {_shipped_model_id()}


def test_legacy_config_upload_names_the_shipped_model() -> None:
    upload = (
        ROOT / "lma-nova-sonic-config-stack/source/lambda_functions/nova_sonic_config_upload.py"
    )
    assert _one(r"'modelId':\s*'([^']+)'", upload) == _shipped_model_id()
