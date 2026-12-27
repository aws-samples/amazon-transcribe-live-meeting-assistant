# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""RealtimeTable: connections, subscriptions, the journal, revocations and VP commands.

``DynamoStore`` keeps them in the table (layout in ``keys``); ``MemoryStore``
keeps them in a dict, for unit tests and the local API server. Both answer the
same calls, so the publisher, the WebSocket handler and ``changesSince`` are
written once.
"""

from __future__ import annotations

import contextlib
import threading
import time
from decimal import Decimal
from typing import Any, Iterable

from . import keys

GSI_BY_USER = "ByUser"


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _decimals(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _decimals(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimals(v) for v in value]
    return value


class Store:
    """The calls every store answers (see ``MemoryStore`` for the semantics)."""

    def put(self, item: dict) -> None:
        raise NotImplementedError

    def put_new(self, item: dict) -> bool:
        """Write ``item`` only if no item has its key; False when one has."""
        raise NotImplementedError

    def get(self, pk: str, sk: str) -> dict | None:
        raise NotImplementedError

    def delete(self, pk: str, sk: str) -> None:
        raise NotImplementedError

    def query(
        self,
        pk: str,
        *,
        after: str | None = None,
        prefix: str | None = None,
        limit: int | None = None,
    ) -> list:
        raise NotImplementedError

    def by_user(self, username: str) -> list:
        raise NotImplementedError

    def last(self, pk: str) -> dict | None:
        """The item of ``pk`` with the highest SK."""
        raise NotImplementedError

    # ── composed operations ─────────────────────────────────────────────────

    def put_connection(
        self, connection_id: str, attributes: dict, now: float | None = None
    ) -> None:
        now = time.time() if now is None else now
        item = {
            **keys.connection(connection_id),
            **attributes,
            "ConnectionId": connection_id,
            "ExpiresAt": int(now) + keys.CONNECTION_TTL_SECONDS,
        }
        if attributes.get("Username"):
            item["GSI1PK"] = f"u#{attributes['Username']}"
        self.put(item)

    def connection(self, connection_id: str) -> dict | None:
        key = keys.connection(connection_id)
        return self.get(key["PK"], key["SK"])

    def put_subscription(
        self,
        connection_id: str,
        subscription_id: str,
        field: str,
        call_id: str | None,
        attributes: dict,
        now: float | None = None,
    ) -> dict:
        # The id is claimed first, with a conditional write, so one id is open
        # once per connection whatever its field and meeting.
        if not self.put_new(
            {
                **keys.subscription_claim(connection_id, subscription_id),
                "ExpiresAt": int(time.time() if now is None else now) + keys.CONNECTION_TTL_SECONDS,
            }
        ):
            raise ValueError(
                f"subscription id {subscription_id} is already open on this connection"
            )
        now = time.time() if now is None else now
        expires = int(now) + keys.CONNECTION_TTL_SECONDS
        item = {
            **keys.subscription(field, call_id, connection_id, subscription_id),
            **attributes,
            "ConnId": connection_id,
            "SubId": subscription_id,
            "Field": field,
            "CallId": call_id,
            "ExpiresAt": expires,
        }
        # The back-reference before the subscription, so a subscription is never
        # stored that the connection's cleanup cannot find; on a failure the
        # items written so far are removed and the id is free again.
        try:
            self.put(
                {
                    **keys.back_reference(connection_id, field, call_id, subscription_id),
                    "ExpiresAt": expires,
                }
            )
            self.put(item)
        except Exception:
            with contextlib.suppress(Exception):
                self.delete_subscription_of(connection_id, subscription_id, field, call_id)
            raise
        return item

    def subscriptions_of(self, connection_id: str) -> list:
        """(field, call_id or None, subscription id) of each subscription of a connection."""
        found = []
        for ref in self.query(f"c#{connection_id}", prefix="s#"):
            _, rest = ref["SK"].split("#", 1)
            field, subscription_id, scope = rest.split("#", 2)
            call_id = None if scope == keys.ANY_MEETING else scope[len("m#") :]
            found.append((field, call_id, subscription_id))
        return found

    def delete_subscription(self, connection_id: str, subscription_id: str) -> bool:
        for field, call_id, found in self.subscriptions_of(connection_id):
            if found == subscription_id:
                self.delete_subscription_of(connection_id, subscription_id, field, call_id)
                return True
        return False

    def delete_subscription_of(
        self, connection_id: str, subscription_id: str, field: str, call_id: str | None
    ) -> None:
        """Delete one subscription named in full (its back-reference and id too)."""
        key = keys.subscription(field, call_id, connection_id, subscription_id)
        ref = keys.back_reference(connection_id, field, call_id, subscription_id)
        claim = keys.subscription_claim(connection_id, subscription_id)
        self.delete(key["PK"], key["SK"])
        self.delete(ref["PK"], ref["SK"])
        self.delete(claim["PK"], claim["SK"])

    def delete_connection(self, connection_id: str) -> None:
        for field, call_id, subscription_id in self.subscriptions_of(connection_id):
            self.delete_subscription_of(connection_id, subscription_id, field, call_id)
        key = keys.connection(connection_id)
        self.delete(key["PK"], key["SK"])

    def subscriptions(self, field: str, call_id: str | None) -> list:
        """The subscriptions to ``field`` that a message about ``call_id`` may reach:
        those naming the meeting, and those naming none."""
        found = list(self.query(keys.subscription_partition(field, None)))
        if call_id:
            found += self.query(keys.subscription_partition(field, call_id))
        return found

    def put_journal(
        self,
        partition: str,
        seq: str,
        attributes: dict,
        now: float | None = None,
        ttl_seconds: int = keys.JOURNAL_TTL_SECONDS,
    ) -> None:
        now = time.time() if now is None else now
        self.put(
            {
                "PK": partition,
                "SK": seq,
                **attributes,
                "ExpiresAt": int(now) + ttl_seconds,
            }
        )

    def journal(self, partition: str, after: str, limit: int) -> list:
        return self.query(partition, after=after, limit=limit)

    def revoke_user(self, username: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.put(
            {
                **keys.revocation(username),
                "RevokedAfter": int(now),
                "ExpiresAt": int(now) + keys.REVOCATION_TTL_SECONDS,
            }
        )

    def revoked_after(self, username: str) -> int | None:
        key = keys.revocation(username)
        item = self.get(key["PK"], key["SK"])
        return int(item["RevokedAfter"]) if item and item.get("RevokedAfter") is not None else None

    def connections_of(self, username: str) -> list:
        return [item["ConnectionId"] for item in self.by_user(username) if item.get("ConnectionId")]


class MemoryStore(Store):
    """A store in a dict: items by (PK, SK), queried in SK order."""

    def __init__(self) -> None:
        self.items: dict = {}
        self._lock = threading.Lock()

    def put(self, item: dict) -> None:
        with self._lock:
            self.items[(item["PK"], item["SK"])] = dict(item)

    def put_new(self, item: dict) -> bool:
        with self._lock:
            if (item["PK"], item["SK"]) in self.items:
                return False
            self.items[(item["PK"], item["SK"])] = dict(item)
            return True

    def get(self, pk: str, sk: str) -> dict | None:
        found = self.items.get((pk, sk))
        return dict(found) if found else None

    def delete(self, pk: str, sk: str) -> None:
        with self._lock:
            self.items.pop((pk, sk), None)

    def query(self, pk, *, after=None, prefix=None, limit=None) -> list:
        with self._lock:
            found = sorted(
                (dict(item) for (p, _), item in self.items.items() if p == pk),
                key=lambda item: item["SK"],
            )
        if after is not None:
            found = [item for item in found if item["SK"] > after]
        if prefix is not None:
            found = [item for item in found if item["SK"].startswith(prefix)]
        return found[:limit] if limit else found

    def last(self, pk: str) -> dict | None:
        found = self.query(pk)
        return found[-1] if found else None

    def by_user(self, username: str) -> list:
        with self._lock:
            return [dict(i) for i in self.items.values() if i.get("GSI1PK") == f"u#{username}"]


class DynamoStore(Store):
    """A store in RealtimeTable, through a boto3 DynamoDB client."""

    def __init__(self, client: Any, table: str) -> None:
        from boto3.dynamodb.types import TypeDeserializer, TypeSerializer  # noqa: PLC0415

        self.client = client
        self.table = table
        self._serialize = TypeSerializer().serialize
        self._deserialize = TypeDeserializer().deserialize

    def _wire(self, item: dict) -> dict:
        return {k: self._serialize(_decimals(v)) for k, v in item.items() if v is not None}

    def _item(self, raw: dict) -> dict:
        return _plain({k: self._deserialize(v) for k, v in raw.items()})

    def put(self, item: dict) -> None:
        self.client.put_item(TableName=self.table, Item=self._wire(item))

    def put_new(self, item: dict) -> bool:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        try:
            self.client.put_item(
                TableName=self.table,
                Item=self._wire(item),
                ConditionExpression="attribute_not_exists(PK)",
            )
            return True
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def get(self, pk: str, sk: str) -> dict | None:
        raw = self.client.get_item(
            TableName=self.table, Key={"PK": {"S": pk}, "SK": {"S": sk}}, ConsistentRead=True
        ).get("Item")
        return self._item(raw) if raw else None

    def delete(self, pk: str, sk: str) -> None:
        self.client.delete_item(TableName=self.table, Key={"PK": {"S": pk}, "SK": {"S": sk}})

    def _pages(self, params: dict, limit: int | None) -> Iterable[dict]:
        count = 0
        while True:
            response = self.client.query(**params)
            for raw in response.get("Items", []):
                yield self._item(raw)
                count += 1
                if limit and count >= limit:
                    return
            start = response.get("LastEvaluatedKey")
            if not start:
                return
            params = {**params, "ExclusiveStartKey": start}

    def query(self, pk, *, after=None, prefix=None, limit=None) -> list:
        if after is not None and prefix is not None and limit:
            # DynamoDB would apply Limit before the prefix filter.
            raise ValueError("query: after, prefix and limit cannot be combined")
        condition = "PK = :pk"
        values: dict = {":pk": {"S": pk}}
        if after is not None:
            condition += " AND SK > :after"
            values[":after"] = {"S": after}
        elif prefix is not None:
            condition += " AND begins_with(SK, :prefix)"
            values[":prefix"] = {"S": prefix}
        params = {
            "TableName": self.table,
            "KeyConditionExpression": condition,
            "ExpressionAttributeValues": values,
        }
        if limit:
            params["Limit"] = limit
        found = list(self._pages(params, limit))
        if after is not None and prefix is not None:
            found = [item for item in found if item["SK"].startswith(prefix)]
        return found

    def last(self, pk: str) -> dict | None:
        response = self.client.query(
            TableName=self.table,
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": {"S": pk}},
            ScanIndexForward=False,
            Limit=1,
        )
        items = response.get("Items") or []
        return self._item(items[0]) if items else None

    def by_user(self, username: str) -> list:
        params = {
            "TableName": self.table,
            "IndexName": GSI_BY_USER,
            "KeyConditionExpression": "GSI1PK = :u",
            "ExpressionAttributeValues": {":u": {"S": f"u#{username}"}},
        }
        return list(self._pages(params, None))
