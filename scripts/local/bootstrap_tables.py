# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Create the tables the stacks declare, in the DynamoDB endpoint a client is given.

Every ``AWS::DynamoDB::Table`` the stacks declare is created as
``<prefix>-<LogicalId>`` (keys, attribute definitions, secondary indexes and
time-to-live as in the template; on-demand billing). Existing tables are left
as they are, so running it twice is harmless. The local deployment
(``local_deployment.py``) creates its tables in DynamoDB Local with
``create_tables``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import templates  # noqa: E402

TOKEN_SECRET_SUFFIX = "api-token-secret"


def token_secret_name(prefix: str) -> str:
    return f"{prefix}/{TOKEN_SECRET_SUFFIX}"


def create_tables(dynamodb, prefix: str, out=print) -> dict:
    """Create each table (``{logical id: local name}``)."""
    names = {}
    existing = set(dynamodb.list_tables().get("TableNames") or [])
    for logical_id, arguments in templates.tables().items():
        name = templates.table_name(prefix, logical_id)
        names[logical_id] = name
        if name in existing:
            out(f"table {name}: exists")
            continue
        arguments = dict(arguments)
        ttl = arguments.pop("_ttl", None)
        dynamodb.create_table(TableName=name, **arguments)
        dynamodb.get_waiter("table_exists").wait(
            TableName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 60}
        )
        if ttl:
            dynamodb.update_time_to_live(
                TableName=name, TimeToLiveSpecification={"Enabled": True, "AttributeName": ttl}
            )
        out(f"table {name}: created")
    return names
