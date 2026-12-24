# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of lma_realtime.vp_commands: the Virtual Participant's command queue."""

from __future__ import annotations

import hashlib
import json

import boto3
import pytest
from botocore.stub import Stubber

from lma_realtime import keys, vp_commands
from lma_realtime.store import DynamoStore, MemoryStore

NOW = 1_800_000_000.0
CALL = "Weekly sync - 2026-12-24-10:00:00.000"


def _command(tool: str = "new_page") -> dict:
    return {"commandId": "c-1", "toolName": tool, "arguments": json.dumps({"url": "https://a"})}


def test_the_queue_name_is_sixteen_hex_characters_of_the_call_ids_sha256() -> None:
    expected = hashlib.sha256(CALL.encode()).hexdigest()[:16]
    assert vp_commands.call_id_hash(CALL) == expected
    assert vp_commands.partition(CALL) == f"vpcmd#{expected}"


def test_a_queued_command_is_read_in_order_and_removed() -> None:
    store = MemoryStore()
    source = keys.SequenceSource(writer_id="aaaaaa", clock=lambda: NOW)
    first = vp_commands.enqueue(store, CALL, _command(), now=NOW, sequence=source)
    second = vp_commands.enqueue(store, CALL, _command("take_screenshot"), now=NOW, sequence=source)
    items = vp_commands.pending(store, CALL)
    assert [i["SK"] for i in items] == [first, second]
    body = json.loads(items[0]["Command"])
    assert body == {**_command(), "CallId": CALL}
    assert items[0]["CreatedAt"] == int(NOW)
    assert items[0]["ExpiresAt"] == int(NOW) + keys.VP_COMMAND_TTL_SECONDS
    assert [i["SK"] for i in vp_commands.pending(store, CALL, after=first)] == [second]
    vp_commands.remove(store, CALL, first)
    assert [i["SK"] for i in vp_commands.pending(store, CALL)] == [second]


def test_another_meetings_queue_is_not_read() -> None:
    store = MemoryStore()
    vp_commands.enqueue(store, CALL, _command(), now=NOW)
    assert vp_commands.pending(store, CALL + "x") == []


@pytest.mark.parametrize("tool", ["evaluate_script", "", None])
def test_only_the_browser_tools_are_queued(tool) -> None:
    with pytest.raises(ValueError):
        vp_commands.enqueue(MemoryStore(), CALL, _command(tool), now=NOW)


def test_a_command_names_its_meeting() -> None:
    with pytest.raises(ValueError):
        vp_commands.enqueue(MemoryStore(), "", _command(), now=NOW)


def test_the_dynamodb_item_is_a_put_under_the_vpcmd_partition() -> None:
    client = boto3.client("dynamodb", region_name="us-east-1")
    store = DynamoStore(client, "realtime")
    source = keys.SequenceSource(writer_id="bbbbbb", clock=lambda: NOW)
    with Stubber(client) as stub:
        stub.add_response(
            "put_item",
            {},
            {
                "TableName": "realtime",
                "Item": {
                    "PK": {"S": vp_commands.partition(CALL)},
                    "SK": {"S": f"{int(NOW * 1000):013d}-bbbbbb-000000"},
                    "Command": {
                        "S": json.dumps({**_command(), "CallId": CALL}, separators=(",", ":"))
                    },
                    "CreatedAt": {"N": str(int(NOW))},
                    "ExpiresAt": {"N": str(int(NOW) + keys.VP_COMMAND_TTL_SECONDS)},
                },
            },
        )
        vp_commands.enqueue(store, CALL, _command(), now=NOW, sequence=source)
        stub.assert_no_pending_responses()
