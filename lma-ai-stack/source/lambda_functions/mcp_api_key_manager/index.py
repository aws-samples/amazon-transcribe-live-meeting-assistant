"""
MCP API Key Manager Lambda
Handles generate/list/revoke of per-user MCP API keys via AppSync.

Each key carries a scope, chosen when it is generated: "read" (the default),
for the MCP tools that change nothing, or "read-write", for every tool. A key
stored before keys had scopes has no Scope attribute and is listed, and
authorized, as "legacy": the tools the server offered such keys, and the read
tools added since.

A listed key carries lastUsedAt, which the authorizer records on the key's item
at most once per 15 minutes (null until the key is first used after that began).
A new key stores its owner's Cognito sub, which the authorizer uses to record the
owner's last activity without reading the user pool.
"""

import hashlib
import logging
import os
import uuid
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

dynamodb = boto3.resource("dynamodb")
TABLE_NAME = os.environ.get("MCP_API_KEYS_TABLE", "")

READ = "read"
READ_WRITE = "read-write"
SCOPES = (READ, READ_WRITE)
# A key stored without a scope; never assigned to a new key.
LEGACY = "legacy"


def stored_scope(item):
    """A stored key's scope, as the authorizer reads it."""
    scope = item.get("Scope")
    if scope in (None, ""):
        return LEGACY
    return READ_WRITE if scope == READ_WRITE else READ


def handler(event, context):
    field = event.get("info", {}).get("fieldName", "")
    identity = event.get("identity", {})
    username = identity.get("username", "")
    groups = identity.get("groups") or []
    is_admin = "Admin" in groups

    logger.info(f"API Key Manager - field={field}, user={username}")

    if not username:
        return error("Not authenticated")

    if field == "generateMCPApiKey":
        scope = (event.get("arguments") or {}).get("scope")
        if scope in (None, ""):
            scope = READ
        if scope not in SCOPES:
            return error(f"scope must be one of: {', '.join(SCOPES)}", ValueError)
        return generate_key(username, is_admin, scope, identity.get("sub") or "")
    elif field == "revokeMCPApiKey":
        prefix = event.get("arguments", {}).get("keyPrefix", "")
        return revoke_key(username, prefix)
    elif field == "listMCPApiKeys":
        return list_keys(username)
    else:
        return error(f"Unknown operation: {field}")


def generate_key(username, is_admin, scope=READ, sub=""):
    table = dynamodb.Table(TABLE_NAME)

    # Check if user already has a key
    existing = table.query(
        IndexName="UserIdIndex",
        KeyConditionExpression=Key("UserId").eq(username),
    ).get("Items", [])

    if existing:
        return error(
            "You already have an API key. Revoke it first to generate a new one.", ConflictError
        )

    # Generate key
    raw_key = f"lma_{uuid.uuid4()}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    prefix = raw_key[:12]
    now = datetime.now(timezone.utc).isoformat()

    item = {
        "KeyHash": key_hash,
        "UserId": username,
        "Username": username,
        "IsAdmin": "true" if is_admin else "false",
        "KeyPrefix": prefix,
        "CreatedAt": now,
        "Enabled": "true",
        "Scope": scope,
    }
    if sub:
        item["UserSub"] = sub
    table.put_item(Item=item)

    logger.info(f"Generated API key for {username}, prefix={prefix}, scope={scope}")

    return {
        "keyValue": raw_key,
        "keyPrefix": prefix,
        "createdAt": now,
        "scope": scope,
    }


def revoke_key(username, prefix):
    table = dynamodb.Table(TABLE_NAME)

    # Find user's key matching prefix
    items = table.query(
        IndexName="UserIdIndex",
        KeyConditionExpression=Key("UserId").eq(username),
    ).get("Items", [])

    target = next((i for i in items if i.get("KeyPrefix") == prefix), None)
    if not target:
        return error("Key not found", NotFoundError)

    table.delete_item(Key={"KeyHash": target["KeyHash"]})
    logger.info(f"Revoked API key for {username}, prefix={prefix}")
    return True


def list_keys(username):
    table = dynamodb.Table(TABLE_NAME)
    items = table.query(
        IndexName="UserIdIndex",
        KeyConditionExpression=Key("UserId").eq(username),
    ).get("Items", [])

    return [
        {
            "keyPrefix": i.get("KeyPrefix", ""),
            "createdAt": i.get("CreatedAt", ""),
            "enabled": i.get("Enabled") == "true",
            "scope": stored_scope(i),
            "lastUsedAt": i.get("LastUsedAt") or None,
        }
        for i in items
    ]


class ConflictError(Exception):
    """A key the caller already holds: the REST API answers it with 409."""


class NotFoundError(Exception):
    """A key the caller does not hold: the REST API answers it with 404 (its status
    follows the class name)."""


def error(msg, kind=Exception):
    """Raise ``msg``; ``kind`` decides the REST status (ValueError 400, NotFoundError 404,
    ConflictError 409; Exception 500)."""
    raise kind(msg)
