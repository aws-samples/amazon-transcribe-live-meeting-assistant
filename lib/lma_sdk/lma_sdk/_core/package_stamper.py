# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Deploy-time custom resource that adds a stack's configuration to prebuilt zips.

The browser extension and the desktop capture app are downloads served from the
web bucket, and each must carry the deployment's endpoints and identifiers in a
JSON file. The publish builds or packages them once (``npm run build`` for the
extension; one source zip per platform for the desktop app) and uploads the zips
to the artifacts bucket. On Create and Update this function, for each entry of
``Packages``:

1. reads ``SourceKey`` from ``SourceBucket``;
2. writes a copy to ``TargetKey`` in ``TargetBucket`` with one file added at the
   zip's root, ``ConfigName``, holding ``Config`` as JSON (``json.dumps``, so a
   quote or newline in a message is escaped correctly). Every other entry, its
   name, its permissions and its timestamp, is copied unchanged;

then invalidates ``DistributionId`` (when given), as the build this replaces did.

Delete is a no-op: the downloads stay in the web bucket until the stack deletes
it, as before. A failure during an update rollback is logged and answered with
success, so that the rollback completes.

The publisher inlines this file verbatim as the function's ``ZipFile`` code in the
two templates in place of the package stamper code token, so it imports only the standard
library and boto3.
"""

import json
import logging
import os
import tempfile
import time
import urllib.request
import zipfile

import boto3

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

SUCCESS = "SUCCESS"
FAILED = "FAILED"
MAX_REASON = 1000
_CLIENTS = {}


class StampError(Exception):
    """A failure whose message is the reason CloudFormation shows."""


def client(service):
    """One client per service, reused across warm invocations; tests replace this."""
    if service not in _CLIENTS:
        _CLIENTS[service] = boto3.client(service)
    return _CLIENTS[service]


def config_body(config):
    """``Config`` as the bytes of the JSON file, refusing anything but strings."""
    if not isinstance(config, dict) or not config:
        raise StampError("Config must be a non-empty map")
    for name, value in config.items():
        if not isinstance(value, str):
            raise StampError(f"Config {name} is not a string")
    return (json.dumps(config, indent=2) + "\n").encode()


def packages(props):
    entries = props.get("Packages")
    if not isinstance(entries, list) or not entries:
        raise StampError("Packages must be a non-empty list")
    for entry in entries:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(k), str) and entry.get(k)
            for k in ("SourceKey", "TargetKey", "ConfigName")
        ):
            raise StampError(f"each package needs SourceKey, TargetKey and ConfigName: {entry}")
        if "/" in entry["ConfigName"] or entry["ConfigName"].startswith("."):
            raise StampError(f"ConfigName {entry['ConfigName']!r} must be a plain file name")
    return entries


def stamp_zip(source_path, target_path, config_name, body):
    """Copy ``source_path`` to ``target_path``, replacing or adding ``config_name``."""
    with zipfile.ZipFile(source_path) as source, zipfile.ZipFile(
        target_path, "w", zipfile.ZIP_DEFLATED
    ) as target:
        for info in source.infolist():
            if info.filename == config_name:
                continue
            target.writestr(info, source.read(info))
        added = zipfile.ZipInfo(config_name, date_time=time.gmtime()[:6])
        added.compress_type = zipfile.ZIP_DEFLATED
        added.external_attr = 0o644 << 16
        target.writestr(added, body)


def stamp(props):
    source_bucket = str(props.get("SourceBucket") or "")
    target_bucket = str(props.get("TargetBucket") or "")
    if not source_bucket or not target_bucket:
        raise StampError("SourceBucket and TargetBucket are required")
    body = config_body(props.get("Config"))
    written = []
    with tempfile.TemporaryDirectory() as work:
        for number, entry in enumerate(packages(props)):
            source_path = os.path.join(work, f"source-{number}.zip")
            target_path = os.path.join(work, f"target-{number}.zip")
            client("s3").download_file(source_bucket, entry["SourceKey"], source_path)
            stamp_zip(source_path, target_path, entry["ConfigName"], body)
            client("s3").upload_file(
                target_path,
                target_bucket,
                entry["TargetKey"],
                ExtraArgs={"ContentType": "application/zip"},
            )
            written.append(entry["TargetKey"])
            LOGGER.info("wrote s3://%s/%s", target_bucket, entry["TargetKey"])
    distribution = str(props.get("DistributionId") or "")
    if distribution:
        client("cloudfront").create_invalidation(
            DistributionId=distribution,
            InvalidationBatch={
                "Paths": {"Quantity": len(written), "Items": [f"/{key}" for key in written]},
                "CallerReference": f"lma-package-{time.time_ns()}",
            },
        )
    return {"Keys": ",".join(written)}


def stack_status(stack_id):
    try:
        stacks = client("cloudformation").describe_stacks(StackName=stack_id).get("Stacks") or []
        return stacks[0].get("StackStatus") if stacks else None
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.warning("cannot read the stack status: %s", error)
        return None


def physical_id(event):
    if event.get("PhysicalResourceId"):
        return str(event["PhysicalResourceId"])
    parts = str(event.get("StackId", "")).split("/")
    stack = parts[1] if len(parts) > 2 else "stack"
    return f"{stack}-{event.get('LogicalResourceId', 'Package')}"


def handle(event):
    request = event.get("RequestType")
    if request == "Delete":
        return {"Status": SUCCESS, "Reason": "downloads are kept", "Data": {}}
    if request not in ("Create", "Update"):
        return {"Status": FAILED, "Reason": f"unknown RequestType {request!r}", "Data": {}}
    try:
        data = stamp(event.get("ResourceProperties") or {})
        return {"Status": SUCCESS, "Reason": f"wrote {data['Keys']}", "Data": data}
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.exception("stamping failed")
        status = stack_status(str(event.get("StackId", ""))) if request == "Update" else None
        if status and status.startswith("UPDATE_ROLLBACK"):
            return {
                "Status": SUCCESS,
                "Reason": f"{status}: {error}; ignored so that the rollback completes",
                "Data": {},
            }
        return {"Status": FAILED, "Reason": f"{type(error).__name__}: {error}", "Data": {}}


def send(event, result):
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


def handler(event, _context):
    logged = {k: v for k, v in event.items() if k != "ResponseURL"}
    LOGGER.info("event: %s", json.dumps(logged, default=str))
    result = handle(event)
    send(event, result)
    return result
