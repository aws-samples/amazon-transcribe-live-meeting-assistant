# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""getVirtualParticipant reads the Virtual Participant's row consistently.

The call event processor reads a Virtual Participant's row through this
resolver right after creating its meeting, to publish the requests to be added
kept on the row (call_event_processor/participant_list_requests.py). The
request side reads the row and the meeting consistently after keeping a request
(advance_consent_resolver, tested in its test_index.py). With both sides
consistent, a request kept while the meeting is being created is read by at
least one of them; see docs/meeting-consent.md.
"""

from __future__ import annotations

from pathlib import Path

from port_evaluate import port

DYNAMODB = (
    Path(__file__).resolve().parents[1]
    / "source"
    / "lambda_layers"
    / "configuration_layer"
    / "lma_api"
    / "dynamodb.py"
)


def test_get_virtual_participant_is_a_consistent_get_item() -> None:
    """The dispatcher's port of the read asks for a consistent GetItem, and the
    executor passes the flag to DynamoDB."""
    from lma_api.appsync import Context  # noqa: PLC0415  (port_evaluate puts the layer on the path)

    request = port("virtual_participants", "get_vp_request")(Context({"id": "vp-1"}, {}))
    assert request["operation"] == "GetItem"
    assert request["consistentRead"] is True
    assert 'params["ConsistentRead"] = True' in DYNAMODB.read_text(encoding="utf-8")


def test_the_call_event_processor_reads_the_row_through_get_virtual_participant() -> None:
    """The consistency above is what the START's read relies on, so it must be this read."""
    module = (
        Path(__file__).resolve().parents[1]
        / "source"
        / "lambda_functions"
        / "call_event_processor"
        / "participant_list_requests.py"
    ).read_text(encoding="utf-8")
    assert "dsl.Query.getVirtualParticipant" in module
