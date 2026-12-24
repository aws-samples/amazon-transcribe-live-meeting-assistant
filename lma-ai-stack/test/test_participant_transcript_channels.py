# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The channels a Participant's live transcript leaves out are the rest of the enum.

onAddParticipantTranscriptSegment delivers a meeting's transcript segments to a
Participant on the meeting's sharing list, without the assistant's channels.
The realtime publisher (``lma_realtime.filters``) names the channels it leaves
out, so the schema's Channel enum and the transcript's stored channels must
account for every value: a new Channel value fails here until it is placed on
one side or the other. The filter's behaviour itself is tested in
``lma_realtime/test_lma_realtime.py`` and, against AppSync's recorded output, in
``test_api_ops_match_appsync.py``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
LAYER = AI_STACK / "source" / "lambda_layers" / "configuration_layer"
LMA_CHANNELS = LAYER / "lma_channels" / "__init__.py"
SUBSCRIPTIONS = LAYER / "lma_api" / "specs" / "subscription_map.json"
sys.path.insert(0, str(LAYER))

from lma_realtime import filters  # noqa: E402


def _load_lma_channels():
    spec = importlib.util.spec_from_file_location("lma_channels_for_test", LMA_CHANNELS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _channel_enum() -> list[str]:
    body = re.search(
        r"^enum Channel \{(.*?)^\}", SCHEMA.read_text(encoding="utf-8"), re.S | re.M
    ).group(1)
    return [
        line.split()[0]
        for line in body.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_the_channels_left_out_are_the_rest_of_the_enum() -> None:
    assistant = set(filters.ASSISTANT_CHANNELS)
    transcript = set(_load_lma_channels().STORED_TRANSCRIPT_CHANNELS)
    assert assistant and not assistant & transcript
    assert assistant | transcript == set(_channel_enum())


def test_the_subscription_plan_leaves_out_the_assistant_channels() -> None:
    plan = json.loads(SUBSCRIPTIONS.read_text(encoding="utf-8"))["subscriptions"][
        "onAddParticipantTranscriptSegment"
    ]
    assert set(plan["excluded_channels"]) == set(filters.ASSISTANT_CHANNELS)
