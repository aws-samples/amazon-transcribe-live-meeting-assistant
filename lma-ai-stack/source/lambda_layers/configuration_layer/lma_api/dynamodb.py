# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""AppSync's DynamoDB data source: a request document run against a table.

The ports in ``lma_api.ops`` render the same request documents the AppSync
templates render (``{"operation": "PutItem", "key": ..., "attributeValues": ...,
"condition": ...}``). ``execute`` runs one with boto3 and gives back what
AppSync gave the response template as ``$ctx.result``:

* GetItem: the item, or None;
* PutItem: the item written; UpdateItem: the item after the update (ALL_NEW);
  DeleteItem: the item deleted (ALL_OLD), or None;
* Query and Scan: ``{"items": [...], "nextToken": ..., "scannedCount": n}``,
  ``nextToken`` an opaque string, signed with ``LMA_API_TOKEN_SECRET``;
* TransactWriteItems: ``{"keys": [...], "cancellationReasons": None}``;
* BatchGetItem: ``{"data": {table: [items]}, "unprocessedKeys": {...}}``.

Items come back as plain values (numbers as int or float). A DynamoDB error is
returned as ``$ctx.error`` would carry it, ``{"type": "DynamoDB:<Code>",
"message": ...}``, for the response port to handle as the template did.

Typed values arrive in AppSync's form (``{"N": 5}``, ``{"NULL": None}``) and
are converted to the wire form boto3 sends (``{"N": "5"}``, ``{"NULL": True}``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from decimal import Decimal
from typing import Any

from boto3.dynamodb.types import TypeDeserializer

_DESERIALIZER = TypeDeserializer()


class DataSourceError(Exception):
    """A request the data source refused or failed, as ``$ctx.error``.

    ``result`` is what AppSync still puts in ``$ctx.result`` alongside the
    error: for a cancelled transaction, ``{"keys": None, "cancellationReasons":
    [{"type": <code>, "message": ...}, ...]}``; otherwise None.
    """

    def __init__(self, error_type: str, message: str, data: Any = None, result: Any = None):
        super().__init__(message)
        self.error = {"type": error_type, "message": message}
        if data is not None:
            self.error["data"] = data
        self.result = result


# ── typed values ────────────────────────────────────────────────────────────


def _number_text(value: Any) -> str:
    if isinstance(value, bool):
        raise ValueError("a boolean is not a DynamoDB number")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def wire(value: Any) -> Any:
    """An AppSync typed value in the form boto3's client sends."""
    if isinstance(value, dict) and len(value) == 1:
        ((kind, inner),) = value.items()
        if kind == "N":
            return {"N": _number_text(inner)}
        if kind == "NS":
            return {"NS": [_number_text(v) for v in inner]}
        if kind == "NULL":
            return {"NULL": True}
        if kind == "M":
            return {"M": {k: wire(v) for k, v in inner.items()}}
        if kind == "L":
            return {"L": [wire(v) for v in inner]}
        if kind in ("S", "SS", "BOOL", "B", "BS"):
            return {kind: inner}
    raise ValueError(f"not a DynamoDB typed value: {value!r:.80}")


def wire_map(values: dict | None) -> dict:
    return {k: wire(v) for k, v in (values or {}).items()}


def plain(value: Any) -> Any:
    """Deserialized DynamoDB data with numbers as int or float and sets as lists."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return [plain(v) for v in sorted(value, key=str)]
    return value


def item(raw: dict | None) -> dict | None:
    if raw is None:
        return None
    return plain({k: _DESERIALIZER.deserialize(v) for k, v in raw.items()})


# ── expressions ─────────────────────────────────────────────────────────────


def _expression(block: dict | None, prefix: str, params: dict) -> None:
    """Add an AppSync expression block (expression, names, values) to ``params``."""
    if not block:
        return
    expression = block.get("expression")
    if expression:
        params[prefix] = expression
    names = block.get("expressionNames") or {}
    values = block.get("expressionValues") or {}
    if names:
        params.setdefault("ExpressionAttributeNames", {}).update(names)
    if values:
        params.setdefault("ExpressionAttributeValues", {}).update(wire_map(values))


#: The secret every nextToken is signed with (HMAC-SHA256 of its key), so a
#: token is accepted only as this API issued it. Required: without it no token
#: is issued or accepted, and a read with a next page fails.
TOKEN_SECRET_ENV = "LMA_API_TOKEN_SECRET"


def _signature(body: bytes) -> str:
    secret = os.environ.get(TOKEN_SECRET_ENV, "")
    if not secret:
        raise DataSourceError(
            "DynamoDB:ValidationException", f"No {TOKEN_SECRET_ENV} is configured for nextToken"
        )
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _token(key: dict | None) -> str | None:
    if not key:
        return None
    body = json.dumps(key, sort_keys=True, separators=(",", ":")).encode()
    return f"{base64.urlsafe_b64encode(body).decode()}.{_signature(body)}"


def _start_key(token: str | None) -> dict | None:
    if not token:
        return None
    encoded, _, given = token.partition(".")
    try:
        body = base64.urlsafe_b64decode(encoded.encode())
        key = json.loads(body.decode())
    except ValueError as error:
        raise DataSourceError("DynamoDB:ValidationException", "Invalid nextToken") from error
    if not hmac.compare_digest(_signature(body), given):
        raise DataSourceError("DynamoDB:ValidationException", "Invalid nextToken")
    if not isinstance(key, dict) or not all(isinstance(v, dict) for v in key.values()):
        raise DataSourceError("DynamoDB:ValidationException", "Invalid nextToken")
    return key


def _client_error(error: Exception) -> DataSourceError:
    response = getattr(error, "response", None) or {}
    code = (response.get("Error") or {}).get("Code") or type(error).__name__
    message = (response.get("Error") or {}).get("Message") or str(error)
    result = None
    if code == "TransactionCanceledException":
        reasons = [
            {"type": reason.get("Code"), "message": reason.get("Message")}
            for reason in response.get("CancellationReasons") or []
        ]
        result = {"keys": None, "cancellationReasons": reasons}
    if code == "ConditionalCheckFailedException":
        message = f"The conditional request failed ({message})"
    return DataSourceError(f"DynamoDB:{code}", message, result=result)


# ── operations ──────────────────────────────────────────────────────────────


def _write_params(request: dict, table: str) -> dict:
    params: dict = {"TableName": table, "Key": wire_map(request.get("key"))}
    _expression(request.get("condition"), "ConditionExpression", params)
    return params


def execute(request: dict, table: str, client: Any) -> Any:
    """Run one AppSync DynamoDB request document; raise ``DataSourceError``."""
    from botocore.exceptions import ClientError  # noqa: PLC0415

    operation = request.get("operation")
    try:
        if operation == "GetItem":
            params = {"TableName": table, "Key": wire_map(request["key"])}
            if request.get("consistentRead"):
                params["ConsistentRead"] = True
            if request.get("projection"):
                _expression(request["projection"], "ProjectionExpression", params)
            return item(client.get_item(**params).get("Item"))
        if operation == "PutItem":
            params = {
                "TableName": table,
                "Item": {**wire_map(request.get("attributeValues")), **wire_map(request["key"])},
            }
            _expression(request.get("condition"), "ConditionExpression", params)
            client.put_item(**params)
            return item(params["Item"])
        if operation == "UpdateItem":
            params = _write_params(request, table)
            _expression(request.get("update"), "UpdateExpression", params)
            params["ReturnValues"] = "ALL_NEW"
            return item(client.update_item(**params).get("Attributes"))
        if operation == "DeleteItem":
            params = _write_params(request, table)
            params["ReturnValues"] = "ALL_OLD"
            return item(client.delete_item(**params).get("Attributes"))
        if operation in ("Query", "Scan"):
            params = {"TableName": table}
            if operation == "Query":
                _expression(request.get("query"), "KeyConditionExpression", params)
            if request.get("index"):
                params["IndexName"] = request["index"]
            _expression(request.get("filter"), "FilterExpression", params)
            if request.get("limit"):
                params["Limit"] = int(request["limit"])
            if request.get("scanIndexForward") is False:
                params["ScanIndexForward"] = False
            if request.get("consistentRead"):
                params["ConsistentRead"] = True
            if request.get("select"):
                params["Select"] = request["select"]
            if request.get("projection"):
                _expression(request["projection"], "ProjectionExpression", params)
            start = _start_key(request.get("nextToken"))
            if start:
                params["ExclusiveStartKey"] = start
            call = client.query if operation == "Query" else client.scan
            response = call(**params)
            return {
                "items": [item(raw) for raw in response.get("Items", [])],
                "nextToken": _token(response.get("LastEvaluatedKey")),
                "scannedCount": response.get("ScannedCount", 0),
            }
        if operation == "TransactWriteItems":
            transact = []
            for entry in request.get("transactItems") or []:
                target = entry.get("table") or table
                kind = entry["operation"]
                params = {"TableName": target, "Key": wire_map(entry.get("key"))}
                _expression(entry.get("condition"), "ConditionExpression", params)
                if kind == "PutItem":
                    params["Item"] = {**wire_map(entry.get("attributeValues")), **params.pop("Key")}
                    transact.append({"Put": params})
                elif kind == "UpdateItem":
                    _expression(entry.get("update"), "UpdateExpression", params)
                    transact.append({"Update": params})
                elif kind == "DeleteItem":
                    transact.append({"Delete": params})
                elif kind == "ConditionCheck":
                    transact.append({"ConditionCheck": params})
                else:
                    raise DataSourceError(
                        "DynamoDB:ValidationException", f"Unknown operation {kind}"
                    )
            client.transact_write_items(TransactItems=transact)
            return {
                "keys": [
                    item(entry.get("key") and wire_map(entry["key"]))
                    for entry in request.get("transactItems") or []
                ],
                "cancellationReasons": None,
            }
        if operation == "BatchGetItem":
            tables = request.get("tables") or {}
            params = {
                "RequestItems": {
                    name: {
                        "Keys": [wire_map(k) for k in spec.get("keys", [])],
                        **({"ConsistentRead": True} if spec.get("consistentRead") else {}),
                    }
                    for name, spec in tables.items()
                }
            }
            response = client.batch_get_item(**params)
            return {
                "data": {
                    name: [item(raw) for raw in response.get("Responses", {}).get(name, [])]
                    for name in tables
                },
                "unprocessedKeys": response.get("UnprocessedKeys") or {},
            }
    except ClientError as error:
        raise _client_error(error) from error
    raise DataSourceError("DynamoDB:ValidationException", f"Unsupported operation {operation!r}")
