# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The image bootstrap: the custom resource that fills a stack's image repository.

This module and ``oci_ecr.py`` are the source of ``ImageBootstrapFunction`` in the
websocket transcriber and virtual participant stacks. The publisher concatenates the
two files (``inline.build_inline_code``) into the function's inline ``ZipFile`` code,
dropping the import block between the ``lma-inline`` markers below, because inline
the names it imports are defined earlier in the same file. So this module, like
``oci_ecr.py``, imports only the standard library, boto3 and botocore. Ported from
the GenAI IDP accelerator's bootstrap, reduced to its copy mode.

``Custom::LmaImageBootstrap`` (``Mode: copy``)
    Copies the images the image list names (``SourceBucket``, ``ManifestKey``,
    ``ManifestSha256``; see :func:`source_for`) from the published OCI layout into
    the stack's repository (``RepositoryUri``), byte for byte, skipping what is
    present. On Update it then deletes every image whose digest is in neither the
    new set nor the set the previous properties name, which keeps exactly two
    generations: the current one and the one a rollback returns to. If the previous
    image list cannot be read, nothing is deleted. The physical id is a function of
    the image digests, and ``Data`` carries ``RepositoryUri`` and ``ImageCount``.

    With ``Components`` (a JSON spec, see ``components.py``), the image the spec
    names is then completed in the repository with the components the publish left
    out, downloaded here from their publishers, and ``Data.ImageDigest`` is the
    completed image's digest, which the task definition pins. A completed image is
    tagged with a hash of its inputs, so a repeated run finds it and downloads
    nothing, and the garbage collection keeps the previous generation's.

Delete is a no-op in every stack status. On a stack delete the repository is emptied
by the stack's own resources; during a rollback, or when an update replaces or
renames the resource, the images must stay. The stack status is still read and
logged, so the cases are told apart in the log.

Rollback. CloudFormation sends Update with the previous properties while the stack
is in ``UPDATE_ROLLBACK_IN_PROGRESS``. During any ``UPDATE_ROLLBACK*`` status a copy
error is logged and answered with success, because a failed rollback leaves the
stack in ``UPDATE_ROLLBACK_FAILED``; the previous generation's images are still in
the repository, kept by the garbage collection above.

Continuation. A copy that cannot finish before the invocation's deadline invokes this
function again asynchronously with the same event, and only the invocation that
finishes answers CloudFormation. Each invocation re-checks which blobs are present, so
a duplicated delivery costs time, not correctness. The chain's clock starts when the
first invocation does, and the copier's deadline is the earlier of the invocation's
and the chain's (the resource's ``ServiceTimeout`` less ``ANSWER_MARGIN``). The chain
stops with a named failure when too little of that time is left to start another
invocation, when an invocation makes no progress, or when the stack's status changes
under it; and garbage collection is skipped if the status changed during the final
invocation.

IAM. The role's grants may still be propagating when the resource is created, so an
``AccessDenied`` on a Create is retried for ``IAM_RETRY_SECONDS`` before it is
reported.
"""

import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# lma-inline: begin source-only imports
from lma_sdk._core.image_bootstrap.oci_ecr import (
    DEFAULT_BLOB_BYTES_PER_SECOND,
    DEFAULT_RESERVE_SECONDS,
    DEFAULT_WORKERS,
    MAX_BLOB_ESTIMATE_SECONDS,
    AccessDeniedError,
    Copier,
    OciEcrError,
    S3Source,
    default_ecr_client,
    garbage_collect,
    load_images_manifest,
    parse_repository_uri,
    require_lambda_image_host,
    select_images,
    split_manifest_key,
)
from lma_sdk._core.image_bootstrap.components import (
    COMPONENT_SECONDS,
    COMPONENT_TAG_PREFIX,
    NeedsTime,
    complete,
    existing_completion,
    parse_components,
)

# lma-inline: end source-only imports

LOG = logging.getLogger()
LOG.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

MODES = ("copy",)
CONTINUATION_KEY = "LmaImageBootstrapContinuation"
#: The resource's ServiceTimeout when its properties do not say (CloudFormation's
#: maximum, and what the templates set).
SERVICE_TIMEOUT_SECONDS = 3600
#: Kept free at the end of the chain for the last invocation to put the images,
#: verify them and answer.
ANSWER_MARGIN = 60
#: A backstop on the chain's length in invocations. Each invocation copies for at
#: most its 900 s less the copier's 120 s reserve, so an hour holds five.
MAX_INVOCATIONS = 5
#: Upload threads; the copier's default, a module constant so a test can pin one.
COPY_WORKERS = DEFAULT_WORKERS
#: The upload rate the deadline assumes per blob; the copier's default.
BLOB_BYTES_PER_SECOND = DEFAULT_BLOB_BYTES_PER_SECOND
#: How long an AccessDenied on a Create is retried while a new grant propagates.
IAM_RETRY_SECONDS = 60
IAM_RETRY_INTERVAL = 15
SUCCESS = "SUCCESS"
FAILED = "FAILED"
#: CloudFormation refuses a response body over 4096 bytes; the reason is kept short.
MAX_REASON = 1500
MANIFEST_NAME = "images.json"
#: Where the components are downloaded and their layer written (raise the
#: function's EphemeralStorage for them).
COMPONENTS_WORK_DIR = "/tmp/lma-components"  # nosec B108 - the Lambda function's own /tmp

_CLIENTS: dict[str, Any] = {}


class BootstrapError(Exception):
    """A failure whose message is the reason CloudFormation shows."""


class Result:
    """What to answer CloudFormation."""

    def __init__(
        self,
        status: str,
        physical_id: str,
        reason: str,
        data: dict[str, str] | None = None,
    ):
        self.status = status
        self.physical_id = physical_id
        self.reason = reason
        self.data = data or {}

    def as_dict(self) -> dict[str, Any]:
        return {
            "Status": self.status,
            "PhysicalResourceId": self.physical_id,
            "Reason": self.reason,
            "Data": self.data,
        }


# --- AWS clients ------------------------------------------------------------------


def region_of(event: dict[str, Any]) -> str:
    """The stack's Region, from its ARN, else the function's own."""
    parts = str(event.get("StackId", "")).split(":")
    if len(parts) > 3 and parts[2] == "cloudformation" and parts[3]:
        return parts[3]
    return os.environ.get("AWS_REGION", "")


def client(service: str, region: str) -> Any:
    """A client per service, reused across warm invocations; tests replace this."""
    key = f"{service}:{region}"
    if key not in _CLIENTS:
        if service == "ecr":
            _CLIENTS[key] = default_ecr_client(region)
        else:
            # CloudFormation and Lambda answer quickly or not at all: a short connect
            # timeout turns a VPC with no route to them into a prompt, named failure.
            fast = service in ("cloudformation", "lambda")
            _CLIENTS[key] = boto3.client(
                service,
                region_name=region,
                config=Config(
                    connect_timeout=5 if fast else 20,
                    read_timeout=30 if fast else 120,
                    max_pool_connections=64,
                    retries={"mode": "standard", "max_attempts": 3 if fast else 10},
                ),
            )
    return _CLIENTS[key]


def now() -> float:
    return time.time()


# --- the stack ---------------------------------------------------------------------


class Stack:
    """The stack that owns the resource, and its status, read once per invocation."""

    def __init__(self, event: dict[str, Any]):
        self.stack_id = str(event.get("StackId", ""))
        self.region = region_of(event)
        self._read = False
        self._status: str | None = None
        self._updated = ""
        self.unreadable = False

    def operation(self) -> str:
        """The stack operation in progress, as ``<status>@<last updated time>``.

        Two forward updates both read ``UPDATE_IN_PROGRESS``; the time an update
        started is what tells them apart.
        """
        status = self.status(required=False)
        return f"{status}@{self._updated}" if status else ""

    def refresh(self) -> str | None:
        """The status read again, best effort."""
        self._read = False
        return self.status(required=False)

    def status(self, required: bool = True) -> str | None:
        """The stack status, or ``None`` when no CloudFormation stack has this id.

        With ``required=False`` an unreadable status is also ``None`` (for Delete,
        where it is only logged).
        """
        if self._read:
            return self._status
        try:
            response = client("cloudformation", self.region).describe_stacks(
                StackName=self.stack_id
            )
            stacks = response.get("Stacks") or []
            self._status = stacks[0].get("StackStatus") if stacks else None
            self._updated = (
                str(stacks[0].get("LastUpdatedTime") or "") if stacks else ""
            )
            self.unreadable = False
        except ClientError as error:
            message = str(error.response.get("Error", {}).get("Message", error))
            if "does not exist" in message:
                self._status = None
            elif required:
                raise BootstrapError(
                    f"cannot read the status of {self.stack_id}: {message}"
                ) from None
            else:
                LOG.warning("cannot read the stack status: %s", message)
                self._status = None
                self.unreadable = True
        except BotoCoreError as error:
            if required:
                raise BootstrapError(
                    f"cannot reach the CloudFormation API ({error}). In a VPC with no "
                    "route to the internet, add an interface endpoint for "
                    f"com.amazonaws.{self.region}.cloudformation."
                ) from None
            LOG.warning("cannot reach the CloudFormation API: %s", error)
            self._status = None
            self.unreadable = True
        self._read = True
        return self._status


def in_rollback(status: str | None) -> bool:
    return bool(status and status.startswith("UPDATE_ROLLBACK"))


def classify_delete(status: str | None) -> str:
    """Why a Delete arrived, read from the stack status, in words for the log."""
    if status is None:
        return "no CloudFormation stack status (the status was unreadable)"
    if status == "DELETE_IN_PROGRESS":
        return "the stack is being deleted; the repository's own cleanup removes the images"
    if status == "ROLLBACK_IN_PROGRESS":
        return "a failed stack create is rolling back"
    if in_rollback(status):
        return "an update is rolling back; the previous generation keeps its images"
    if status == "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS":
        return (
            "an update replaced or renamed this resource; its successor owns the images"
        )
    return f"unexpected stack status {status}"


# --- helpers ------------------------------------------------------------------------


def stable_physical_id(event: dict[str, Any]) -> str:
    """The id CloudFormation sent, else one fixed per stack and resource."""
    if event.get("PhysicalResourceId"):
        return str(event["PhysicalResourceId"])
    parts = str(event.get("StackId", "")).split("/")
    stack = parts[1] if len(parts) > 2 else ""
    logical = str(event.get("LogicalResourceId", "image-bootstrap"))
    return f"{stack}-{logical}" if stack else logical


def generation_id(digests: set[str]) -> str:
    """``images-<16 hex>``, a function of the set of image digests alone."""
    joined = "\n".join(sorted(digests)).encode()
    return "images-" + hashlib.sha256(joined).hexdigest()[:16]


def source_for(props: dict[str, Any], region: str) -> S3Source | None:
    """The layout named by ``SourceBucket`` and ``ManifestKey``, or ``None`` if empty.

    ``ManifestKey`` is the content-addressed ``<layout>/manifests/sha256-<hex>.json``
    the publisher stamps, which a re-publish of the same version cannot replace (an
    ``<layout>/images.json`` is read too). The blobs are under the layout prefix.
    An empty ``ManifestKey`` means the release carries no image layout.
    """
    key = str(props.get("ManifestKey") or "")
    if not key:
        return None
    bucket = str(props.get("SourceBucket") or "")
    if not bucket:
        raise BootstrapError("ManifestKey is set but SourceBucket is empty")
    split = split_manifest_key(key)
    if split is None:
        raise BootstrapError(
            f"ManifestKey {key!r} names neither an {MANIFEST_NAME} nor a "
            "manifests/sha256-<hex>.json"
        )
    prefix, name = split
    return S3Source(bucket, prefix, s3_client=client("s3", region), manifest_name=name)


def selected_records(source: S3Source, props: dict[str, Any]) -> list[dict[str, Any]]:
    stacks = props.get("Stacks")
    if isinstance(stacks, str):
        stacks = [s for s in stacks.split(",") if s]
    records = select_images(
        load_images_manifest(source, props.get("ManifestSha256") or None),
        stacks=stacks or None,
    )
    if not records:
        raise BootstrapError(
            f"no image in {source.describe()}/{source.manifest_name} matches "
            f"Stacks {stacks}"
        )
    return records


def repository(props: dict[str, Any], region: str) -> Any:
    ref = parse_repository_uri(str(props.get("RepositoryUri") or ""), region)
    suffix = str(props.get("UrlSuffix") or "")
    if not suffix:
        suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    require_lambda_image_host(ref, region, suffix)
    return ref


def chain_limit(props: dict[str, Any]) -> float:
    """Seconds from the chain's start until its answer is due."""
    try:
        timeout = int(props.get("ServiceTimeout") or SERVICE_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        timeout = SERVICE_TIMEOUT_SECONDS
    return max(60, min(timeout, SERVICE_TIMEOUT_SECONDS)) - ANSWER_MARGIN


def chain_start(event: dict[str, Any]) -> float:
    """When the chain's first invocation started (this one's, for the first)."""
    state = event.get(CONTINUATION_KEY) or {}
    return float(state.get("startedAt") or event.get("_lmaInvocationStart") or now())


def deadline_of(context: Any, event: dict[str, Any]) -> Any:
    """The seconds left: the invocation's, or the chain's when that is less."""
    end = chain_start(event) + chain_limit(event.get("ResourceProperties") or {})

    def left() -> float:
        chain = end - now()
        if context is None or not hasattr(context, "get_remaining_time_in_millis"):
            return chain
        return min(context.get_remaining_time_in_millis() / 1000.0, chain)

    return left


# --- copy ---------------------------------------------------------------------------


def copy(event: dict[str, Any], context: Any, stack: Stack) -> Result | None:
    """Copy the images; ``None`` when a continuation was started instead."""
    props = event.get("ResourceProperties") or {}
    ref = repository(props, stack.region)
    source = source_for(props, stack.region)
    if source is None:
        return Result(
            SUCCESS,
            generation_id(set()),
            "this release publishes no image layout; nothing to copy",
            {"RepositoryUri": ref.uri, "ImageCount": "0"},
        )
    records = selected_records(source, props)
    spec = parse_components(props.get("Components"))
    copier = Copier(
        ref,
        source,
        ecr_client=client("ecr", stack.region),
        workers=COPY_WORKERS,
        blob_bytes_per_second=BLOB_BYTES_PER_SECOND,
        deadline=deadline_of(context, event),
        log=LOG.info,
    )
    outcome = copier.copy(records)
    LOG.info("copy: %s", json.dumps(outcome.to_dict(), default=str))
    if not outcome.complete:
        chain_left = chain_start(event) + chain_limit(props) - now()
        if chain_left < DEFAULT_RESERVE_SECONDS + MAX_BLOB_ESTIMATE_SECONDS and (
            outcome.blobs_uploaded == 0
        ):
            raise BootstrapError(
                "the copy did not finish within the resource's ServiceTimeout; "
                f"{len(outcome.remaining_blobs)} blobs remain"
            )
        if outcome.blobs_uploaded == 0:
            raise BootstrapError(
                f"the copy into {ref.uri} made no progress in one invocation; "
                f"{len(outcome.remaining_blobs)} blobs remain"
            )
        start_continuation(event, context, stack)
        return None
    digests = {r["digest"] for r in records}
    data = {"RepositoryUri": ref.uri, "ImageCount": str(len(digests))}
    completed = ""
    if spec is not None:
        record = component_record(records, spec)
        try:
            completion = complete(
                copier,
                source,
                record,
                spec,
                work_dir=COMPONENTS_WORK_DIR,
                deadline=deadline_of(context, event),
                log=LOG.info,
            )
        except NeedsTime:
            chain_left = chain_start(event) + chain_limit(props) - now()
            if chain_left < COMPONENT_SECONDS + DEFAULT_RESERVE_SECONDS:
                raise BootstrapError(
                    "the components could not be added before the resource's "
                    f"ServiceTimeout: {int(chain_left)} s were left after the copy"
                ) from None
            completion = None
        if completion is not None:
            LOG.info("components: %s", json.dumps(completion.to_dict(), default=str))
        if completion is None or not completion.complete:
            start_continuation(event, context, stack)
            return None
        digests.add(completion.digest)
        data["ImageDigest"] = completion.digest
        completed = f"; {completion.components} added as {completion.digest}"
    collected = "no previous generation"
    state = event.get(CONTINUATION_KEY) or {}
    began = state.get("stackOperation") or stack.operation()
    unreadable_at_start = not began and stack.unreadable
    if event["RequestType"] == "Update":
        stack.refresh()
        now_operation = stack.operation()
        if stack.unreadable or unreadable_at_start:
            collected = "stack status unreadable before the collection, nothing deleted"
        elif began and now_operation and now_operation != began:
            # A newer operation owns the repository now; its generations are not
            # the ones this request knows about.
            collected = f"stack moved from {began} to {now_operation}, nothing deleted"
        else:
            collected = collect_garbage(
                copier, digests, event.get("OldResourceProperties"), stack.region
            )
    LOG.info("garbage collection: %s", collected)
    return Result(
        SUCCESS,
        generation_id(digests),
        f"{len(digests)} images in {ref.uri} ({outcome.blobs_uploaded} blobs, "
        f"{outcome.bytes_uploaded} bytes copied){completed}; {collected}",
        data,
    )


def component_record(records: list[dict[str, Any]], spec: dict[str, Any]) -> dict[str, Any]:
    """The record of the image the components spec names."""
    for record in records:
        if record["key"] == spec["image"]:
            return record
    raise BootstrapError(
        f"Components names the image {spec['image']!r}, which the image list does not hold"
    )


def collect_garbage(copier: Copier, current: set[str], old: Any, region: str) -> str:
    """Delete images in neither ``current`` nor the generation ``old`` names."""
    if not isinstance(old, dict) or not old:
        return "no previous generation"
    previous: set[str] = set()
    try:
        old_source = source_for(old, region)
        if old_source is not None:
            old_records = selected_records(old_source, old)
            previous = {r["digest"] for r in old_records}
            old_spec = parse_components(old.get("Components"))
            if old_spec is not None:
                found, _ = existing_completion(
                    copier, old_source, component_record(old_records, old_spec), old_spec
                )
                if found:
                    previous.add(found)
    except (OciEcrError, BootstrapError, ValueError) as error:
        LOG.warning("previous image list unreadable: %s", error)
        return f"previous image list unreadable, nothing deleted ({error})"
    keep = current | previous
    if not keep:
        return "no image to keep, nothing deleted"
    try:
        result = garbage_collect(copier, keep, managed_tag_prefixes=(COMPONENT_TAG_PREFIX,))
    except OciEcrError as error:
        LOG.warning("garbage collection failed: %s", error)
        return f"garbage collection failed, nothing more deleted ({error})"
    for failure in result.failures:
        LOG.warning("BatchDeleteImage failure: %s", failure)
    return (
        f"{len(result.deleted)} images of older generations deleted, "
        f"{len(result.kept_foreign)} kept as not the bootstrap's"
    )


def start_continuation(event: dict[str, Any], context: Any, stack: Stack) -> None:
    state = dict(event.get(CONTINUATION_KEY) or {})
    state["invocation"] = int(state.get("invocation", 1)) + 1
    state.setdefault("startedAt", chain_start(event))
    state.setdefault("stackStatus", stack.status(required=False))
    state.setdefault("stackOperation", stack.operation())
    left = (
        chain_start(event) + chain_limit(event.get("ResourceProperties") or {}) - now()
    )
    if left < DEFAULT_RESERVE_SECONDS:
        raise BootstrapError(
            "the copy did not finish within the resource's ServiceTimeout; "
            f"{int(left)} s were left, too few to start another invocation"
        )
    payload = {k: v for k, v in event.items() if k != "_lmaInvocationStart"}
    payload[CONTINUATION_KEY] = state
    LOG.info("deadline reached; continuing in invocation %s", state["invocation"])
    try:
        client("lambda", stack.region).invoke(
            FunctionName=context.invoked_function_arn,
            InvocationType="Event",
            Payload=json.dumps(payload).encode(),
        )
    except (ClientError, BotoCoreError) as error:
        raise BootstrapError(
            f"cannot start the next copy invocation: {error}"
        ) from None


def check_continuation(event: dict[str, Any], stack: Stack) -> None:
    """Refuse to go on with a chain that is too long or whose stack moved on."""
    state = event.get(CONTINUATION_KEY)
    if not state:
        return
    limit = chain_limit(event.get("ResourceProperties") or {})
    elapsed = now() - chain_start(event)
    if elapsed > limit - DEFAULT_RESERVE_SECONDS:
        raise BootstrapError(
            f"the copy did not finish within the resource's ServiceTimeout ({int(elapsed)}"
            f" s across {state.get('invocation')} invocations)"
        )
    if int(state.get("invocation", 1)) > MAX_INVOCATIONS:
        raise BootstrapError(
            f"the copy did not finish within the resource's ServiceTimeout: it took "
            f"more than {MAX_INVOCATIONS} invocations"
        )
    began = state.get("stackStatus")
    status = stack.status(required=False)
    if began and status and status != began:
        raise BootstrapError(
            f"the stack moved from {began} to {status} while the copy was running; "
            "stopping"
        )
    operation = state.get("stackOperation")
    if operation and stack.operation() and stack.operation() != operation:
        raise BootstrapError(
            f"a newer stack operation ({stack.operation()}) started while the copy "
            "was running; stopping"
        )


# --- the entry point -----------------------------------------------------------------


def handle(event: dict[str, Any], context: Any) -> Result | None:
    props = event.get("ResourceProperties") or {}
    mode = props.get("Mode") or "copy"
    stack = Stack(event)
    request = event.get("RequestType")
    if request == "Delete":
        # First, whatever the properties say: a Delete that failed would wedge the
        # stack operation.
        why = classify_delete(stack.status(required=False))
        LOG.info("Delete of %s: %s; nothing to do", event.get("LogicalResourceId"), why)
        return Result(SUCCESS, stable_physical_id(event), f"nothing deleted: {why}")
    if mode not in MODES:
        raise BootstrapError(f"Mode {mode!r} is not one of {', '.join(MODES)}")
    if request not in ("Create", "Update"):
        raise BootstrapError(f"RequestType {request!r} is not Create, Update or Delete")
    event = dict(event)
    event.setdefault("_lmaInvocationStart", now())
    status = stack.status(required=False)
    try:
        check_continuation(event, stack)
        return copy_with_retry(event, context, stack)
    except (
        OciEcrError,
        BootstrapError,
        ClientError,
        BotoCoreError,
        ValueError,
    ) as error:
        if not in_rollback(status):
            raise
        LOG.warning("ignored during %s: %s", status, error)
        data = {"RepositoryUri": str(props.get("RepositoryUri") or "")}
        digest = rollback_image_digest(props, stack)
        if digest:
            data["ImageDigest"] = digest
        return Result(
            SUCCESS,
            stable_physical_id(event),
            f"{status}: {error}; ignored so that the rollback completes (the previous "
            "generation's images were kept)",
            data,
        )


def rollback_image_digest(props: dict[str, Any], stack: Stack) -> str:
    """The completed image of ``props``, if the repository has it; else ``""``."""
    try:
        spec = parse_components(props.get("Components"))
        source = source_for(props, stack.region)
        if spec is None or source is None:
            return ""
        ref = repository(props, stack.region)
        copier = Copier(ref, source, ecr_client=client("ecr", stack.region), log=LOG.info)
        record = component_record(selected_records(source, props), spec)
        found, _ = existing_completion(copier, source, record, spec)
        return found or ""
    except (OciEcrError, BootstrapError, ClientError, BotoCoreError, ValueError) as error:
        LOG.warning("the completed image could not be looked up: %s", error)
        return ""


def copy_with_retry(event: dict[str, Any], context: Any, stack: Stack) -> Result | None:
    """Run the copy, retrying an AccessDenied on a Create while IAM propagates."""
    started = now()
    while True:
        try:
            return copy(event, context, stack)
        except AccessDeniedError as error:
            waited = now() - started
            # A Create, or an Update that changed the repository (and so the grant
            # attached in the same update), may meet a grant still propagating.
            props = event.get("ResourceProperties") or {}
            old = event.get("OldResourceProperties") or {}
            fresh_grant = event.get("RequestType") == "Create" or (
                props.get("RepositoryUri") != old.get("RepositoryUri")
            )
            if not fresh_grant or waited >= IAM_RETRY_SECONDS:
                raise
            LOG.warning("access denied after %d s, retrying: %s", waited, error)
            time.sleep(IAM_RETRY_INTERVAL)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    logged = {k: v for k, v in event.items() if k != "ResponseURL"}
    LOG.info("event: %s", json.dumps(logged, default=str))
    try:
        result = handle(event, context)
    except Exception as error:
        LOG.exception("failed")
        physical = (
            event.get("PhysicalResourceId")
            if event.get("RequestType") != "Create"
            else None
        ) or stable_physical_id(event)
        result = Result(FAILED, physical, f"{type(error).__name__}: {error}")
    if result is None:
        return {"Status": "CONTINUED"}
    send(event, result, context)
    return result.as_dict()


def send(event: dict[str, Any], result: Result, context: Any = None) -> None:
    """PUT the response to the pre-signed ``ResponseURL``, retrying a few times."""
    url = str(event.get("ResponseURL") or "")
    if not url:
        LOG.info(
            "no ResponseURL; result %s (physical id %s, Data keys %s)",
            result.status,
            result.physical_id,
            sorted(str(key) for key in (result.data or {})),
        )
        return
    if not url.startswith("https://"):
        LOG.error("refusing a ResponseURL that is not https")
        return
    reason = result.reason
    if context is not None and getattr(context, "log_stream_name", None):
        reason = f"{reason} (log stream {context.log_stream_name})"
    if len(reason) > MAX_REASON:
        reason = reason[: MAX_REASON - 3] + "..."
    body = json.dumps(
        {
            "Status": result.status,
            "Reason": reason,
            "PhysicalResourceId": result.physical_id,
            "StackId": event.get("StackId"),
            "RequestId": event.get("RequestId"),
            "LogicalResourceId": event.get("LogicalResourceId"),
            "NoEcho": False,
            "Data": result.data,
        }
    ).encode()
    request = urllib.request.Request(  # nosec B310 - https only, checked above
        url,
        data=body,
        method="PUT",
        headers={"Content-Type": "", "Content-Length": str(len(body))},
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
                LOG.info("response sent: %s %s", result.status, response.status)
                return
        except (urllib.error.URLError, OSError) as error:
            LOG.warning(
                "sending the response failed (attempt %s): %s", attempt + 1, error
            )
            time.sleep(2**attempt)
    LOG.error("could not send the response to CloudFormation")
