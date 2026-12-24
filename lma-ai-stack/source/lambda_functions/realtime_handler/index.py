#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every route of the realtime WebSocket API: ``$connect``, ``$disconnect``,
``subscribe``, ``unsubscribe``, ``ping`` and ``$default``.

The routes are served by ``lma_realtime.connections.Connections`` (see its
docstring for the protocol and the checks); this module only wires it to
RealtimeTable, to the WebSocket API's management endpoint (frames are posted
back to the connection) and to the meetings table, which subscribing reads with
a consistent read.

Environment: ``REALTIME_TABLE``, ``REALTIME_MANAGEMENT_ENDPOINT``
(``https://<api>.execute-api.<region>.<suffix>/<stage>``), ``EVENT_SOURCING_TABLE``.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from lma_realtime.connections import Connections
from lma_realtime.sender import ApiGatewayManagementSender
from lma_realtime.store import DynamoStore

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_CONFIG = Config(connect_timeout=2, read_timeout=3, retries={"mode": "standard"})
DYNAMODB = boto3.client("dynamodb", config=_CONFIG)
MEETINGS_TABLE = os.environ["EVENT_SOURCING_TABLE"]
_DESERIALIZE = TypeDeserializer().deserialize


def read_meeting(call_id: str) -> dict | None:
    """The meeting row ``c#<CallId>``, read consistently, or None."""
    key = {"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}}
    item = DYNAMODB.get_item(TableName=MEETINGS_TABLE, Key=key, ConsistentRead=True).get("Item")
    if not item:
        return None
    return {name: _DESERIALIZE(value) for name, value in item.items()}


CONNECTIONS = Connections(
    DynamoStore(DYNAMODB, os.environ["REALTIME_TABLE"]),
    ApiGatewayManagementSender(os.environ["REALTIME_MANAGEMENT_ENDPOINT"]),
    read_meeting,
)


def handler(event: dict, context: Any) -> dict:
    return CONNECTIONS.handle(event)
