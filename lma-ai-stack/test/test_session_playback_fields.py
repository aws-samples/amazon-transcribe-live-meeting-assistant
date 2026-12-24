# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting record's per-session playback fields, as the resolvers write them.

A meeting continued by a Virtual Participant rejoin is recorded in one file per capture
session. The meeting page's player plays each session's file at the session's
place on the transcript timeline, and reads three things from the record:

* ``RecordingUrls`` / ``VideoRecordingUrls`` -- every link, oldest first
  (the port of updateCall.request.vtl, for updateRecordingUrl and
  updateVideoRecordingUrl);
* ``RecordingUrlSessions`` / ``VideoRecordingUrlSessions`` -- the session of
  each link at the same index, appended in the same update;
* ``Sessions`` -- each later session's number and offset, appended once by
  the port of startCallSession.request.vtl.

The tests run the dispatcher's ports (lma_api.ops.meeting_writes) offline.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from port_evaluate import evaluate, port

SCHEMA = Path(__file__).resolve().parents[1] / "source" / "api" / "schema.graphql"
UPDATE_CALL = port("meeting_writes", "update_call_request")
START_SESSION = port("meeting_writes", "start_call_session_request")


def test_the_session_input_is_declared_on_each_link_input():
    """The template reads `${field}Session` for the link field the input
    carries, so each link's input must declare it."""
    text = SCHEMA.read_text(encoding="utf-8")
    for field in ("RecordingUrl", "VideoRecordingUrl"):
        block = text[text.index(f"input Update{field}Input {{") :]
        block = block[: block.index("}")]
        assert f"\t{field}Session: Int\n" in block, field


# ── the ports ───────────────────────────────────────────────────────────────


def _update(template, arguments: dict) -> dict:
    response = evaluate(template, {"arguments": arguments})
    assert not response.get("error"), response.get("error")
    return json.loads(response["evaluationResult"])["update"]


@pytest.mark.parametrize(
    ("field", "session", "expected"),
    [
        ("RecordingUrl", 2, {"N": 2}),
        ("VideoRecordingUrl", 3, {"N": 3}),
        ("RecordingUrl", None, {"NULL": True}),
    ],
)
def test_a_link_is_stored_with_its_session(field, session, expected):
    given = {"CallId": "c1", field: "https://bucket/key"}
    if session is not None:
        given[f"{field}Session"] = session
    update = _update(UPDATE_CALL, {"input": given})
    values = update["expressionValues"]
    assert values[f":{field}s"] == {"L": [{"S": "https://bucket/key"}]}
    assert values[f":{field}Sessions"] == {"L": [expected]}
    # Not an attribute of its own.
    assert f"#{field}Session" not in update["expressionNames"]


def test_a_status_write_touches_no_list():
    update = _update(UPDATE_CALL, {"input": {"CallId": "c1", "Status": "ENDED"}})
    assert "list_append" not in update["expression"]


@pytest.mark.parametrize("offset", [317.5, None])
def test_a_started_session_is_listed_with_its_offset(offset):
    given = {"CallId": "c1", "SessionNumber": 2}
    if offset is not None:
        given["SessionOffsetSeconds"] = offset
    update = _update(START_SESSION, {"input": given})
    if offset is None:
        assert "#Sessions" not in update["expression"]
        return
    (entry,) = update["expressionValues"][":session"]["L"]
    assert entry["M"]["SessionNumber"] == {"N": 2}
    assert entry["M"]["OffsetSeconds"] == {"N": offset}
    assert "S" in entry["M"]["StartedAt"]


def test_an_additional_recording_is_declared_on_the_audio_link_input():
    text = SCHEMA.read_text(encoding="utf-8")
    block = text[text.index("input UpdateRecordingUrlInput {") :]
    block = block[: block.index("}")]
    assert "\tAdditionalRecording: Boolean\n" in block


def test_an_additional_recording_is_listed_without_replacing_the_current_link():
    given = {
        "CallId": "c1",
        "RecordingUrl": "https://bucket/key_stamp.wav",
        "RecordingUrlSession": 1,
        "AdditionalRecording": True,
    }
    update = _update(UPDATE_CALL, {"input": given})
    values = update["expressionValues"]
    assert values[":RecordingUrls"] == {"L": [{"S": "https://bucket/key_stamp.wav"}]}
    assert values[":RecordingUrlSessions"] == {"L": [{"N": 1}]}
    assert "#RecordingUrl" not in update["expressionNames"]
    assert ":RecordingUrl" not in values
    assert "#AdditionalRecording" not in update["expressionNames"]


def test_a_sessions_own_recording_replaces_the_current_link():
    given = {"CallId": "c1", "RecordingUrl": "https://bucket/key.wav", "AdditionalRecording": False}
    update = _update(UPDATE_CALL, {"input": given})
    assert update["expressionNames"]["#RecordingUrl"] == "RecordingUrl"
    assert update["expressionValues"][":RecordingUrls"] == {"L": [{"S": "https://bucket/key.wav"}]}
    assert "#AdditionalRecording" not in update["expressionNames"]
