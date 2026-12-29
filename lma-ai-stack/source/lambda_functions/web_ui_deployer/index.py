#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Custom resource that puts the prebuilt web UI into the stack's web bucket.

The publish builds the web UI once (``npm run build``) and uploads the result as
one zip to the artifacts bucket. On Create and Update this function:

1. copies every file of that zip into the web bucket, ``index.html`` last, so a
   browser never loads an ``index.html`` whose scripts are not there yet;
2. writes ``runtime-config.json``, the deployment's own values (user pool, GraphQL
   endpoint, Region and so on), which the UI reads when it starts. The UI bundle
   itself therefore holds nothing specific to one stack;
3. invalidates the CloudFront distribution, so the new files are served at once.

Delete is a no-op: files are never removed, so a browser still running the previous
bundle keeps finding its scripts, and a stack delete empties the bucket itself.
During an update rollback a failure is answered with success, because the files
the previous properties name were written by the update that is being rolled back
from and a failed rollback leaves the stack in ``UPDATE_ROLLBACK_FAILED``.

The function uses only the Python runtime's own modules and boto3, and answers
CloudFormation itself (``send``), like the other deploy-time functions here.
"""

import concurrent.futures
import json
import logging
import mimetypes
import os
import tempfile
import time
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional

import boto3
from botocore.config import Config

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

SUCCESS = "SUCCESS"
FAILED = "FAILED"
RUNTIME_CONFIG_KEY = "runtime-config.json"
INDEX_KEY = "index.html"
#: Files a browser must always revalidate: they name the hashed assets of one build.
NO_CACHE_KEYS = frozenset({INDEX_KEY, RUNTIME_CONFIG_KEY})
UPLOAD_WORKERS = 16
#: CloudFormation refuses a response body over 4096 bytes.
MAX_REASON = 1000
#: Content types the runtime's mimetypes table does not know, or knows wrongly.
CONTENT_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".map": "application/json",
    ".webmanifest": "application/manifest+json",
    ".wasm": "application/wasm",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
    # THIRD-PARTY-LICENSES.txt is UTF-8 (its copyright lines use non-ASCII characters).
    ".txt": "text/plain; charset=utf-8",
}

CLIENT_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 5}, max_pool_connections=32)
_CLIENTS: Dict[str, Any] = {}


class DeployError(Exception):
    """A failure whose message is the reason CloudFormation shows."""


def client(service: str) -> Any:
    """One client per service, reused across warm invocations; tests replace this."""
    if service not in _CLIENTS:
        _CLIENTS[service] = boto3.client(service, config=CLIENT_CONFIG)
    return _CLIENTS[service]


def content_type(key: str) -> str:
    extension = os.path.splitext(key)[1].lower()
    if extension in CONTENT_TYPES:
        return CONTENT_TYPES[extension]
    guessed, _ = mimetypes.guess_type(key)
    return guessed or "application/octet-stream"


def runtime_config(props: Dict[str, Any]) -> Dict[str, str]:
    """The ``RuntimeConfig`` property as a flat map of strings.

    CloudFormation passes every scalar of a custom resource's properties as a
    string, so a value that is not one means the template is wrong.
    """
    config = props.get("RuntimeConfig")
    if not isinstance(config, dict) or not config:
        raise DeployError("RuntimeConfig must be a non-empty map")
    for name, value in config.items():
        if not isinstance(value, str):
            raise DeployError(f"RuntimeConfig {name} is not a string")
    return dict(sorted(config.items()))


def safe_member_names(archive: zipfile.ZipFile) -> List[str]:
    """The file names of ``archive``, refusing any that would leave the bucket root.

    The zip is the publish's own output, so this is a check on that output: an
    absolute path, a ``..`` segment or a backslash means the bundle is malformed.
    """
    names = []
    for info in archive.infolist():
        if info.is_dir():
            continue
        name = info.filename
        parts = name.split("/")
        if name.startswith("/") or "\\" in name or ".." in parts or "" in parts:
            raise DeployError(f"the UI bundle holds an unexpected path: {name!r}")
        names.append(name)
    if INDEX_KEY not in names:
        raise DeployError(f"the UI bundle has no {INDEX_KEY}")
    if RUNTIME_CONFIG_KEY in names:
        raise DeployError(f"the UI bundle must not hold {RUNTIME_CONFIG_KEY}; the stack writes it")
    return names


def put(bucket: str, key: str, body: bytes) -> None:
    extra: Dict[str, Any] = {"ContentType": content_type(key)}
    if key in NO_CACHE_KEYS:
        extra["CacheControl"] = "no-cache"
    client("s3").put_object(Bucket=bucket, Key=key, Body=body, **extra)


def deploy(props: Dict[str, Any]) -> Dict[str, str]:
    source_bucket = str(props.get("SourceBucket") or "")
    assets_key = str(props.get("AssetsKey") or "")
    web_bucket = str(props.get("WebAppBucket") or "")
    distribution = str(props.get("DistributionId") or "")
    if not (source_bucket and assets_key and web_bucket):
        raise DeployError("SourceBucket, AssetsKey and WebAppBucket are required")
    config = runtime_config(props)
    with tempfile.TemporaryDirectory() as work:
        path = os.path.join(work, "ui.zip")
        client("s3").download_file(source_bucket, assets_key, path)
        with zipfile.ZipFile(path) as archive:
            names = safe_member_names(archive)
            assets = [n for n in names if n != INDEX_KEY]
            # Read in the main thread (ZipFile is not safe across threads), upload
            # in parallel: the bundle is a few hundred small files.
            with concurrent.futures.ThreadPoolExecutor(UPLOAD_WORKERS) as pool:
                futures = [
                    pool.submit(put, web_bucket, name, archive.read(name)) for name in assets
                ]
                for future in futures:
                    future.result()
            config_body = (json.dumps(config, indent=1) + "\n").encode()
            put(web_bucket, RUNTIME_CONFIG_KEY, config_body)
            put(web_bucket, INDEX_KEY, archive.read(INDEX_KEY))
    invalidation = ""
    if distribution:
        response = client("cloudfront").create_invalidation(
            DistributionId=distribution,
            InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/*"]},
                "CallerReference": f"lma-web-ui-{time.time_ns()}",
            },
        )
        invalidation = response["Invalidation"]["Id"]
    LOGGER.info(
        "deployed %d files of %s to %s; invalidation %s",
        len(names) + 1,
        assets_key,
        web_bucket,
        invalidation or "none",
    )
    return {"FileCount": str(len(names) + 1), "InvalidationId": invalidation}


def stack_status(stack_id: str) -> Optional[str]:
    """The owning stack's status, or None when it cannot be read."""
    try:
        stacks = client("cloudformation").describe_stacks(StackName=stack_id).get("Stacks") or []
        return stacks[0].get("StackStatus") if stacks else None
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.warning("cannot read the stack status: %s", error)
        return None


def physical_id(event: Dict[str, Any]) -> str:
    if event.get("PhysicalResourceId"):
        return str(event["PhysicalResourceId"])
    parts = str(event.get("StackId", "")).split("/")
    stack = parts[1] if len(parts) > 2 else "stack"
    return f"{stack}-{event.get('LogicalResourceId', 'WebUIDeployment')}"


def handle(event: Dict[str, Any]) -> Dict[str, Any]:
    """The response to send: Status, Reason, Data."""
    request = event.get("RequestType")
    if request == "Delete":
        return {"Status": SUCCESS, "Reason": "files are kept", "Data": {}}
    if request not in ("Create", "Update"):
        return {"Status": FAILED, "Reason": f"unknown RequestType {request!r}", "Data": {}}
    try:
        data = deploy(event.get("ResourceProperties") or {})
        return {"Status": SUCCESS, "Reason": "web UI deployed", "Data": data}
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.exception("deployment failed")
        status = stack_status(str(event.get("StackId", ""))) if request == "Update" else None
        if status and status.startswith("UPDATE_ROLLBACK"):
            return {
                "Status": SUCCESS,
                "Reason": f"{status}: {error}; ignored so that the rollback completes",
                "Data": {},
            }
        return {"Status": FAILED, "Reason": f"{type(error).__name__}: {error}", "Data": {}}


def send(event: Dict[str, Any], result: Dict[str, Any]) -> None:
    """PUT the response to CloudFormation's pre-signed https ``ResponseURL``."""
    url = str(event.get("ResponseURL") or "")
    if not url.startswith("https://"):
        LOGGER.error("no https ResponseURL; result %s", result["Status"])
        return
    body = json.dumps(
        {
            "Status": result["Status"],
            "Reason": str(result["Reason"])[:MAX_REASON],
            "PhysicalResourceId": physical_id(event),
            "StackId": event.get("StackId"),
            "RequestId": event.get("RequestId"),
            "LogicalResourceId": event.get("LogicalResourceId"),
            "NoEcho": False,
            "Data": result["Data"],
        }
    ).encode()
    request = urllib.request.Request(  # nosec B310 - https only, checked above
        url, data=body, method="PUT", headers={"Content-Type": "", "Content-Length": str(len(body))}
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
                LOGGER.info("response sent: %s %s", result["Status"], response.status)
                return
        except OSError as error:
            LOGGER.warning("sending the response failed (attempt %d): %s", attempt + 1, error)
            time.sleep(2**attempt)
    LOGGER.error("could not send the response to CloudFormation")


def handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    logged = {k: v for k, v in event.items() if k != "ResponseURL"}
    LOGGER.info("event: %s", json.dumps(logged, default=str))
    result = handle(event)
    send(event, result)
    return result
