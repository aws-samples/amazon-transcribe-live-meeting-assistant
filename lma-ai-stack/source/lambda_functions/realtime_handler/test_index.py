# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests of the realtime WebSocket handler's wiring (no AWS).

The routes are tested in the configuration layer
(``lma_realtime/test_connections.py``); these cover the module itself: that it
imports with its environment, reads a meeting consistently from the meetings
table and answers a handshake.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
from botocore.stub import Stubber

HERE = Path(__file__).resolve().parent
LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["REALTIME_TABLE"] = "realtime"
os.environ["EVENT_SOURCING_TABLE"] = "meetings"
os.environ["REALTIME_MANAGEMENT_ENDPOINT"] = (
    "https://ws123.execute-api.us-east-1.amazonaws.com/live"
)

sys.path.insert(0, str(LAYER))
_spec = importlib.util.spec_from_file_location("realtime_handler_index", HERE / "index.py")
index = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = index
_spec.loader.exec_module(index)


@pytest.fixture
def dynamodb():
    with Stubber(index.DYNAMODB) as stub:
        yield stub


def test_a_meeting_is_read_consistently_by_its_key(dynamodb) -> None:
    dynamodb.add_response(
        "get_item",
        {"Item": {"PK": {"S": "c#m1"}, "Owner": {"S": "o@example.com"}, "SharedWith": {"L": []}}},
        {
            "TableName": "meetings",
            "Key": {"PK": {"S": "c#m1"}, "SK": {"S": "c#m1"}},
            "ConsistentRead": True,
        },
    )
    assert index.read_meeting("m1") == {"PK": "c#m1", "Owner": "o@example.com", "SharedWith": []}


def test_a_missing_meeting_reads_as_none(dynamodb) -> None:
    dynamodb.add_response(
        "get_item",
        {},
        {
            "TableName": "meetings",
            "Key": {"PK": {"S": "c#m2"}, "SK": {"S": "c#m2"}},
            "ConsistentRead": True,
        },
    )
    assert index.read_meeting("m2") is None


def test_a_handshake_is_stored_and_answered_with_the_subprotocol(dynamodb) -> None:
    dynamodb.add_response("put_item", {})
    answer = index.handler(
        {
            "requestContext": {
                "routeKey": "$connect",
                "connectionId": "k1",
                "authorizer": {
                    "username": "o@example.com",
                    "sub": "s1",
                    "role": "User",
                    "exp": 1,
                    "iat": 0,
                },
            },
            "headers": {"Sec-WebSocket-Protocol": "lma-realtime, lma-realtime.id-token.a.b.c"},
        },
        None,
    )
    assert answer["headers"] == {"Sec-WebSocket-Protocol": "lma-realtime"}
