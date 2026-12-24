#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every AWSJSON value this Lambda returns reaches the client encoded once.

The same check as ``skills_manager/test_awsjson_encoding.py``, for the one field
of the meeting whiteboards function whose result is AWSJSON:
``meetingPlaybookOptions``. The REST dispatcher passes the result through and
carries the AWSJSON value as JSON text, so the handler returns an object and a
client gets that object after one parse.
"""

from __future__ import annotations

import json
from pathlib import Path

import test_playbooks as playbooks_test
from test_index import table  # noqa: F401 (fixture)
from test_playbooks import world  # noqa: F401 (fixture)

ROUTES = (
    Path(__file__).resolve().parents[2]
    / "lambda_layers"
    / "configuration_layer"
    / "lma_api"
    / "specs"
    / "api_routes.json"
)

#: The fields of this Lambda whose result is AWSJSON.
CASES = [("Query", "meetingPlaybookOptions")]


def test_the_dispatcher_passes_the_result_through() -> None:
    fields = json.loads(ROUTES.read_text(encoding="utf-8"))["fields"]
    for type_name, field_name in CASES:
        route = fields[field_name]
        assert route["type"] == type_name
        assert route["function"] == "MeetingWhiteboardsFunction"
        assert route["response"] == "error_passthrough"


def test_the_options_reach_the_client_as_an_object(world) -> None:  # noqa: F811
    result = playbooks_test.options(Title="Sprint 42 planning")
    value = json.loads(json.dumps(result))  # the dispatcher's JSON, read back
    client = json.loads(json.dumps(value))  # the AWSJSON value, parsed once
    assert isinstance(client, dict) and isinstance(client["Playbooks"], list)
    assert client["Suggestions"][0]["SkillId"] == "sprint-planning"
