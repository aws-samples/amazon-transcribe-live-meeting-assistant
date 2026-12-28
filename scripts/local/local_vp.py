# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The local deployment's Virtual Participant (``docs/local-deployment.md``).

On a stack, the Virtual Participant Manager starts a meeting's VP through the
launcher state machine (Step Functions, then ECS ``RunTask`` or a MicroVM), the
VP records its task in the task registry, and ending it is ECS ``StopTask``. A
scheduled VP is started by EventBridge Scheduler from the schedule the
VPScheduler function makes. The VP reaches LMA by invoking its own backend API
function (``VirtualParticipantBackendApiFunction``) with its IAM role, writes to
Kinesis and DynamoDB, and puts its consent evidence images in the recordings
bucket.

A local deployment runs the same manager and the same VP image, and this
module stands in for the rest:

* ``LocalVpLauncher``: the manager's ``StartExecution`` queues a launch job,
  which a ``vp`` container claims (``local-launcher.ts`` in the VP image) and
  runs, one meeting per container; ``StopTask`` asks it to stop; ``DescribeTasks``
  reports the job. A job is recorded in the task registry when it is queued, as
  the manager expects to find it there. A VP that exits without saying how its
  meeting ended, or stops reporting, is marked FAILED. Scheduled VPs are
  launched by ``ScheduledLaunches`` at the time EventBridge would have.
* ``BackendKeys``: a key for each backend container (the VP and the
  transcriber), written where only that container reads it.
* ``BackendEndpoint``: the server's internal port answers Lambda ``Invoke`` of
  a backend API function, and S3 ``PutObject`` of a VP's consent evidence,
  for requests signed with a backend's key. Each key is accepted as its own
  backend caller only, with that caller's identity and field list as
  ``lma-ai-api.yaml`` gives them.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

import templates

LOGGER = logging.getLogger("lma.local.vp")

LOCAL_ACCOUNT = "000000000000"
CLUSTER = "lma-local"
API_TEMPLATE = "lma-ai-stack/deployment/lma-ai-api.yaml"
#: The function allowed to launch and stop Virtual Participants, as on a stack
#: only its role may (states:StartExecution, ecs:StopTask).
MANAGER_FUNCTION = "VirtualParticipantManagerFunction"
#: The local identity's role, as LOCAL_BACKEND_ARN in api_server names it.
BACKEND_ROLE = "lma-local-backend"
STATE_MACHINE_SUFFIX = "-LMAVirtualParticipantScheduler"
TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "ENDED", "CANCELLED"})
#: How long a running VP may go without asking for its state before it is lost.
LOST_AFTER_SECONDS = 180
#: The most vp containers (LMA_LOCAL_VP_SLOTS) that can wait for a job at once.
MAX_SLOTS = 99
#: The longest a claim waits for a job before answering "none".
CLAIM_WAIT_SECONDS = 20
#: How far ahead of its meeting a scheduled VP starts (the VPScheduler's delay).
SCHEDULE_LEAD_SECONDS = 120
SCHEDULE_SCAN_SECONDS = 30
#: How long a launch may wait for a container before it is given up as failed.
PENDING_LIMIT_SECONDS = 30 * 60
VP_OFF = (
    "The Virtual Participant is off in this local deployment "
    "(LMA_LOCAL_VP=off, or LMA_LOCAL_SPEECH=transcribe)."
)
#: How late a scheduled VP may still be launched, after its meeting's start.
MISSED_AFTER_SECONDS = 15 * 60
EVIDENCE_PREFIX = "lma-consent-evidence/"
#: The server's name on the deployment's network. The VP's S3 client addresses
#: a bucket as ``<bucket>.lma``, a network alias of the server.
SERVER_HOST = "lma"
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Backend:
    """One backend container: its caller name, its API function, the other
    functions its role may invoke, and whether it may store consent evidence."""

    caller: str
    api_function: str
    invokes: frozenset = frozenset()
    stores_evidence: bool = False


BACKENDS = {
    "virtual-participant": Backend(
        caller="virtual-participant",
        api_function="VirtualParticipantBackendApiFunction",
        # The meeting assistant's chat questions (STRANDS_LAMBDA_ARN), as the
        # VP's task role may invoke it on a stack.
        invokes=frozenset({"StrandsMeetingAssistFunction"}),
        stores_evidence=True,
    ),
    "transcriber": Backend(caller="transcriber", api_function="TranscriberBackendApiFunction"),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ── keys ────────────────────────────────────────────────────────────────────


class BackendKeys:
    """A key for each backend, kept in the server's state and written into the
    directory only that backend's container mounts (``credentials.json``)."""

    def __init__(self, state: Path) -> None:
        self.path = Path(state) / "backend-keys.json"
        self.keys = self._load_or_create()

    def _load_or_create(self) -> dict:
        if self.path.exists():
            keys = json.loads(self.path.read_text(encoding="utf-8"))
            if all(name in keys for name in BACKENDS):
                return keys
        keys = {
            name: {
                "accessKeyId": "LMALOCAL" + secrets.token_hex(6).upper(),
                "secretAccessKey": secrets.token_urlsafe(30),
                "launcherToken": secrets.token_urlsafe(30),
            }
            for name in BACKENDS
        }
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(keys, handle)
        os.replace(temporary, self.path)
        return keys

    def publish(self, directories: dict) -> None:
        """Write each backend's key to ``directories[name]``, if given.

        The file is readable by the container's own user, whatever its uid:
        the directory is a volume mounted by this server and that container
        only (``docker-compose.yml``)."""
        for name, directory in directories.items():
            if not directory or name not in self.keys:
                continue
            target = Path(directory)
            target.mkdir(parents=True, exist_ok=True)
            temporary = target / ".credentials.json.tmp"
            temporary.write_text(json.dumps(self.keys[name]), encoding="utf-8")
            os.chmod(temporary, 0o644)  # noqa: S103 - see the docstring
            os.replace(temporary, target / "credentials.json")

    def caller_for_key(self, access_key: str) -> tuple:
        """``(backend name, secret)`` for an access key id, or ``(None, None)``."""
        for name, key in self.keys.items():
            if hmac.compare_digest(str(key["accessKeyId"]), str(access_key or "")):
                return name, key["secretAccessKey"]
        return None, None

    def backend_for_launcher_token(self, token: str) -> str | None:
        for name, key in self.keys.items():
            if hmac.compare_digest(str(key["launcherToken"]), str(token or "")):
                return name
        return None


def backend_callers(region: str) -> dict:
    """``{backend name: lma_api.backend.BackendCaller}``, with the field lists
    ``lma-ai-api.yaml`` gives each backend's function and the local identity."""
    from lma_api.backend import caller_from_environment  # noqa: PLC0415

    resources = templates.load(API_TEMPLATE).get("Resources") or {}
    callers = {}
    for name, backend in BACKENDS.items():
        variables = (
            (resources[backend.api_function].get("Properties") or {}).get("Environment") or {}
        ).get("Variables") or {}
        environment = {
            "LMA_BACKEND_CALLER": str(variables["LMA_BACKEND_CALLER"]),
            "LMA_BACKEND_IDENTITY_ARN": (
                f"arn:aws:sts::{LOCAL_ACCOUNT}:assumed-role/{BACKEND_ROLE}/{backend.caller}"
            ),
            "LMA_BACKEND_FIELDS": str(variables["LMA_BACKEND_FIELDS"]).strip(),
            "LMA_BACKEND_DENIED_FIELDS": str(variables.get("LMA_BACKEND_DENIED_FIELDS") or ""),
        }
        caller = caller_from_environment(environment)
        if caller is None or caller.name != backend.caller:
            raise ValueError(
                f"{backend.api_function}'s configuration in {API_TEMPLATE} is unusable"
            )
        callers[name] = caller
    return callers


# ── launches ────────────────────────────────────────────────────────────────


@dataclass
class Job:
    job_id: str
    vp_id: str
    environment: dict
    state: str = "PENDING"  # PENDING, RUNNING, STOPPED
    stop_requested: bool = False
    slot: str = ""
    created: float = field(default_factory=time.time)
    seen: float = field(default_factory=time.time)
    exit_code: Any = None


def _launch_environment(data: dict) -> dict:
    """The VP's per-meeting environment for a launch, as the state machine's
    ``ContainerOverrides`` give a task's (``template.yaml``): no Cognito tokens,
    no stored Zoom account and no video recording, which a local deployment does
    not have."""
    text = lambda name: str(data.get(name) or "")  # noqa: E731
    environment = {
        "MEETING_PLATFORM": text("meetingPlatform"),
        "MEETING_ID": text("meetingID"),
        "MEETING_NAME": text("meetingName"),
        "LMA_USER": text("userName"),
        "VIRTUAL_PARTICIPANT_ID": text("virtualParticipantId"),
        "LMA_USER_SUB": text("userSub"),
        "ENABLE_VIDEO_RECORDING": "false",
        "USER_ACCESS_TOKEN": "",
        "USER_ID_TOKEN": "",
        "USER_REFRESH_TOKEN": "",
        "ZOOM_CREDENTIALS_SECRET_NAME": "",
    }
    if data.get("meetingTime"):
        environment["MEETING_TIME"] = text("meetingTime")
    return environment


class LaunchRefused(ValueError):
    """A launch the stand-in will not queue; the message says why."""


class LocalVpLauncher:
    """Launch jobs for the ``vp`` containers (see the module docstring)."""

    def __init__(
        self,
        *,
        region: str,
        prefix: str,
        registry: Any,
        mark_failed: Callable[[str, str, str], None],
        clock: Callable[[], float] = time.time,
        row_status: Callable[[str], str | None] | None = None,
        state_file: Path | None = None,
        enabled: bool = True,
    ) -> None:
        self.region = region
        #: Whether vp containers run; without them every launch is refused.
        self.enabled = enabled
        self.state_machine_arn = (
            f"arn:aws:states:{region}:{LOCAL_ACCOUNT}:stateMachine:{prefix}{STATE_MACHINE_SUFFIX}"
        )
        self.cluster_arn = f"arn:aws:ecs:{region}:{LOCAL_ACCOUNT}:cluster/{CLUSTER}"
        self.registry = registry
        self.mark_failed = mark_failed
        self.clock = clock
        self.jobs: dict = {}
        self.queue: list = []
        self.lock = threading.Condition()
        #: The VP row's status, read before a job is handed out; None skips the check.
        self.row_status = row_status
        #: Where the jobs are kept, so a restart of the server neither ends the
        #: meetings under way nor forgets the launches waiting for a container.
        self.state_file = Path(state_file) if state_file else None
        self._load()

    def _load(self) -> None:
        if not self.state_file or not self.state_file.exists():
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            LOGGER.warning("could not read %s; starting with no launch jobs", self.state_file)
            return
        now = self.clock()
        for entry in saved.get("jobs") or []:
            job = Job(**{k: entry[k] for k in Job.__dataclass_fields__ if k in entry})
            if job.state == "STOPPED":
                continue
            # A running job's container has until the sweep's limit to ask again.
            job.seen = now
            self.jobs[job.job_id] = job
        self.queue = [j for j in saved.get("queue") or [] if j in self.jobs]

    def _save(self) -> None:
        """Called with the lock held."""
        if not self.state_file:
            return
        kept = [vars(job) for job in self.jobs.values() if job.state != "STOPPED"]
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps({"jobs": kept, "queue": self.queue}), encoding="utf-8")
        os.replace(temporary, self.state_file)

    def task_arn(self, job: Job) -> str:
        return f"arn:aws:ecs:{self.region}:{LOCAL_ACCOUNT}:task/{CLUSTER}/{job.job_id}"

    def _job_for_task(self, task: str) -> Job | None:
        job_id = str(task or "").rsplit("/", 1)[-1]
        return self.jobs.get(job_id)

    # The Virtual Participant Manager's calls (workers.child_handlers).

    def serve(self, caller: str, arguments: dict) -> Any:
        if caller != MANAGER_FUNCTION:
            raise PermissionError(f"{caller} may not launch or stop Virtual Participants")
        operation = arguments.get("operation")
        params = arguments.get("params") or {}
        handlers = {
            "stepfunctions.StartExecution": self.start_execution,
            "ecs.StopTask": self.stop_task,
            "ecs.DescribeTasks": self.describe_tasks,
            # A scheduled VP has no EventBridge schedule locally: its row is
            # what ScheduledLaunches reads, and the manager cancels the row.
            "scheduler.DeleteSchedule": self.delete_schedule,
        }
        if operation not in handlers:
            raise LaunchRefused(f"{operation} is not available in the local deployment")
        return handlers[operation](params)

    def start_execution(self, params: dict) -> dict:
        if params.get("stateMachineArn") != self.state_machine_arn:
            raise LaunchRefused("not the local Virtual Participant launcher")
        if not self.enabled:
            raise LaunchRefused(VP_OFF)
        try:
            launch = json.loads(params.get("input") or "{}")
        except ValueError:
            raise LaunchRefused("the launch input is not JSON") from None
        data = launch.get("data") if isinstance(launch, dict) else None
        if not isinstance(data, dict) or not data.get("virtualParticipantId"):
            raise LaunchRefused("the launch input names no Virtual Participant")
        job = self.enqueue(_launch_environment(data))
        return {
            "executionArn": (
                f"arn:aws:states:{self.region}:{LOCAL_ACCOUNT}:execution:"
                f"{self.state_machine_arn.rsplit(':', 1)[-1]}:{job.job_id}"
            ),
            "startDate": datetime.now(timezone.utc),
        }

    def delete_schedule(self, params: dict) -> dict:
        """A scheduled VP cancelled: a launch already made for it is dropped if it
        is waiting for a container, and stopped if a container has it (it waits
        for the meeting's time there). The schedule's name is the VP's id, as the
        manager names it."""
        vp_id = str(params.get("Name") or "")
        with self.lock:
            for job in self.jobs.values():
                if job.vp_id != vp_id or job.state == "STOPPED":
                    continue
                job.stop_requested = True
                if job.state == "PENDING":
                    job.state = "STOPPED"
                    if job.job_id in self.queue:
                        self.queue.remove(job.job_id)
                LOGGER.info("stopped the launch of cancelled VP %s (job %s)", vp_id, job.job_id)
            self._save()
        return {}

    def enqueue(self, environment: dict) -> Job:
        vp_id = environment["VIRTUAL_PARTICIPANT_ID"]
        job = Job(job_id=uuid.uuid4().hex, vp_id=vp_id, environment=environment)
        job.created = job.seen = self.clock()
        with self.lock:
            self.jobs[job.job_id] = job
            self.queue.append(job.job_id)
            self._save()
            self.lock.notify_all()
        # Where the manager looks for the VP's host when it is ended.
        self.registry.put_item(
            Item={
                "vpId": vp_id,
                "taskArn": self.task_arn(job),
                "clusterArn": self.cluster_arn,
                "launchType": "LOCAL",
                "createdAt": now_iso(),
            }
        )
        LOGGER.info("queued a Virtual Participant launch for %s (job %s)", vp_id, job.job_id)
        return job

    def stop_task(self, params: dict) -> dict:
        job = self._job_for_task(params.get("task", ""))
        if job is None:
            from botocore.exceptions import ClientError  # noqa: PLC0415

            raise ClientError(
                {
                    "Error": {
                        "Code": "InvalidParameterException",
                        "Message": "The task is not found.",
                    },
                    "ResponseMetadata": {"HTTPStatusCode": 400},
                },
                "StopTask",
            )
        with self.lock:
            job.stop_requested = True
            if job.state == "PENDING":
                job.state = "STOPPED"
                if job.job_id in self.queue:
                    self.queue.remove(job.job_id)
            self._save()
        LOGGER.info(
            "asked job %s (%s) to stop: %s", job.job_id, job.vp_id, params.get("reason", "")
        )
        return {"task": self._task(job)}

    def describe_tasks(self, params: dict) -> dict:
        tasks, failures = [], []
        for task in params.get("tasks") or []:
            job = self._job_for_task(task)
            if job is None:
                failures.append({"arn": task, "reason": "MISSING"})
            else:
                tasks.append(self._task(job))
        return {"tasks": tasks, "failures": failures}

    def _task(self, job: Job) -> dict:
        return {
            "taskArn": self.task_arn(job),
            "clusterArn": self.cluster_arn,
            "lastStatus": job.state,
            "desiredStatus": "STOPPED" if job.stop_requested else "RUNNING",
        }

    # The vp containers' calls (BackendEndpoint).

    def claim(self, slot: str, wait: float = CLAIM_WAIT_SECONDS) -> Job | None:
        deadline = self.clock() + wait
        while True:
            with self.lock:
                while not self.queue:
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        return None
                    self.lock.wait(min(remaining, 1.0))
                job = self.jobs[self.queue.pop(0)]
                job.state = "RUNNING"
                job.slot = slot
                job.seen = self.clock()
                self._save()
            status = self.row_status(job.vp_id) if self.row_status else None
            if status in TERMINAL_STATUSES:
                # Ended or cancelled while it waited for a container.
                LOGGER.info("job %s (%s) not started: the VP is %s", job.job_id, job.vp_id, status)
                with self.lock:
                    job.state = "STOPPED"
                    self._save()
                self._forget_registry(job)
                continue
            LOGGER.info("job %s (%s) claimed by %s", job.job_id, job.vp_id, slot)
            return job

    def state(self, job_id: str) -> str | None:
        job = self.jobs.get(job_id)
        if job is None or job.state == "STOPPED":
            return None
        job.seen = self.clock()
        return "stop" if job.stop_requested else "run"

    def done(self, job_id: str, exit_code: Any, signal: Any) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            return
        with self.lock:
            already = job.state == "STOPPED"
            job.state = "STOPPED"
            job.exit_code = exit_code
            self._save()
        LOGGER.info("job %s (%s) ended: exit %s signal %s", job_id, job.vp_id, exit_code, signal)
        self._forget_registry(job)
        if not already and not job.stop_requested and exit_code != 0:
            self.mark_failed(
                job.vp_id,
                "The Virtual Participant stopped unexpectedly. See ./lma-local logs vp.",
                "local:container-exited",
            )

    def sweep(self) -> None:
        """Running jobs that stopped asking for their state: the container was
        killed (out of memory, or Docker stopped)."""
        cutoff = self.clock() - LOST_AFTER_SECONDS
        stale = self.clock() - PENDING_LIMIT_SECONDS
        lost, untaken = [], []
        with self.lock:
            for job in self.jobs.values():
                if job.state == "RUNNING" and job.seen < cutoff:
                    job.state = "STOPPED"
                    lost.append(job)
                elif job.state == "PENDING" and job.created < stale:
                    job.state = "STOPPED"
                    if job.job_id in self.queue:
                        self.queue.remove(job.job_id)
                    untaken.append(job)
            if lost or untaken:
                self._save()
        for job in untaken:
            LOGGER.warning("job %s (%s): no container took it", job.job_id, job.vp_id)
            self._forget_registry(job)
            self.mark_failed(
                job.vp_id,
                "No Virtual Participant container was free to join this meeting. "
                "Raise LMA_LOCAL_VP_SLOTS to run more than one at once.",
                "local:no-free-container",
            )
        for job in lost:
            LOGGER.warning("job %s (%s): its container stopped reporting", job.job_id, job.vp_id)
            self._forget_registry(job)
            if not job.stop_requested:
                self.mark_failed(
                    job.vp_id,
                    "The Virtual Participant's container stopped. Docker may have run out of "
                    "memory; see docs/local-deployment.md.",
                    "local:container-lost",
                )

    def _forget_registry(self, job: Job) -> None:
        try:
            self.registry.delete_item(
                Key={"vpId": job.vp_id},
                ConditionExpression="taskArn = :task",
                ExpressionAttributeValues={":task": self.task_arn(job)},
            )
        except Exception as error:  # noqa: BLE001 - another run's entry, or gone already
            LOGGER.debug("registry entry for %s kept: %s", job.vp_id, error)


class ScheduledLaunches:
    """Launches scheduled VPs at their time, as their EventBridge schedule does:
    ``SCHEDULE_LEAD_SECONDS`` before the meeting, once (``localLaunchedAt``)."""

    def __init__(self, table: Any, launcher: LocalVpLauncher, clock=time.time) -> None:
        self.table = table
        self.launcher = launcher
        self.clock = clock

    def due(self) -> list:
        from boto3.dynamodb.conditions import Attr  # noqa: PLC0415

        horizon = int(self.clock()) + SCHEDULE_LEAD_SECONDS
        found, start = [], None
        while True:
            arguments = {
                "FilterExpression": Attr("status").eq("SCHEDULED")
                & Attr("isScheduled").eq(True)
                & Attr("meetingTime").lte(horizon)
                & Attr("localLaunchedAt").not_exists()
            }
            if start:
                arguments["ExclusiveStartKey"] = start
            page = self.table.scan(**arguments)
            found.extend(page.get("Items") or [])
            start = page.get("LastEvaluatedKey")
            if not start:
                return found

    def run_once(self) -> int:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        launched = 0
        if not self.launcher.enabled:
            return launched
        # A meeting long past (the computer was off at its time) is not joined,
        # as an EventBridge schedule that did not fire then would not be; its VP
        # is marked failed with the reason, so it does not stay Scheduled.
        earliest = int(self.clock()) - MISSED_AFTER_SECONDS
        for row in self.due():
            missed = int(row.get("meetingTime") or 0) < earliest
            try:
                self.table.update_item(
                    Key={"id": row["id"]},
                    UpdateExpression="SET localLaunchedAt = :now",
                    ConditionExpression="#s = :scheduled AND attribute_not_exists(localLaunchedAt)",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":now": now_iso(), ":scheduled": "SCHEDULED"},
                )
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                    continue
                raise
            if missed:
                self.launcher.mark_failed(
                    row["id"],
                    "The meeting's time passed while the local deployment was not running.",
                    "local:schedule-missed",
                )
                continue
            self.launcher.enqueue(
                _launch_environment(
                    {
                        "meetingPlatform": row.get("meetingPlatform"),
                        "meetingID": row.get("meetingId"),
                        "meetingName": row.get("meetingName"),
                        "userName": row.get("owner") or row.get("Owner"),
                        "virtualParticipantId": row["id"],
                        "userSub": row.get("userSub"),
                        "meetingTime": str(int(row.get("meetingTime") or 0)),
                    }
                )
            )
            launched += 1
        return launched


# ── evidence links ──────────────────────────────────────────────────────────

#: The function that signs links to consent evidence images for the meeting page.
CONSENT_RESOLVER = "MeetingConsentResolverFunction"
LINK_PATH = "/local/objects"
MAX_LINK_SECONDS = 7 * 24 * 3600


class EvidenceLinks:
    """Links to consent evidence images, as the meeting page shows them.

    On a stack the meeting consent resolver signs an S3 link to each image. Here
    it signs the same link with a key of the server's own, for the server's
    browser port (``/local/objects/<bucket>/<key>``), and the server checks
    the link's signature and expiry before it serves the image from the local
    object store. The key signs nothing else: the resolver's process is given it
    as its only AWS credential, and its other AWS calls go to the local tables
    or the server.
    """

    def __init__(self, state: Path, objects: Any, bucket: str) -> None:
        path = Path(state) / "evidence-link-key.json"
        if path.exists():
            self.key = json.loads(path.read_text(encoding="utf-8"))
        else:
            self.key = {
                "accessKeyId": "LMALOCALLINK" + secrets.token_hex(4).upper(),
                "secretAccessKey": secrets.token_urlsafe(30),
            }
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(self.key, handle)
        self.objects = objects
        self.bucket = bucket

    def resolver_environment(self, browser_port: int) -> dict:
        return {
            "AWS_ACCESS_KEY_ID": self.key["accessKeyId"],
            "AWS_SECRET_ACCESS_KEY": self.key["secretAccessKey"],
            "AWS_ENDPOINT_URL_S3": f"http://127.0.0.1:{browser_port}{LINK_PATH}",
        }

    def verify(self, host: str, path: str, query: list, now: float | None = None) -> tuple:
        """``(bucket, key)`` of a link this server signed, or ``EndpointRefused``."""
        import hashlib  # noqa: PLC0415
        from urllib.parse import quote  # noqa: PLC0415

        params = dict(query)
        refused = EndpointRefused(403, "Access Denied")
        if len(params) != len(query) or params.get("X-Amz-Algorithm") != "AWS4-HMAC-SHA256":
            raise refused
        parts = str(params.get("X-Amz-Credential") or "").split("/")
        if len(parts) != 5 or parts[3:] != ["s3", "aws4_request"]:
            raise refused
        if not hmac.compare_digest(parts[0], self.key["accessKeyId"]):
            raise refused
        if params.get("X-Amz-SignedHeaders") != "host":
            raise refused
        amz_date = str(params.get("X-Amz-Date") or "")
        try:
            signed_at = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            expires = int(params.get("X-Amz-Expires") or "")
        except ValueError:
            raise refused from None
        current = time.time() if now is None else now
        started = signed_at.timestamp()
        if amz_date[:8] != parts[1] or not 0 < expires <= MAX_LINK_SECONDS:
            raise refused
        if not started - 300 <= current <= started + expires:
            raise refused

        def encode(text: str) -> str:
            return quote(text, safe="-_.~")

        canonical_query = "&".join(
            f"{encode(k)}={encode(v)}" for k, v in sorted(query) if k != "X-Amz-Signature"
        )
        canonical = "\n".join(
            ["GET", path, canonical_query, f"host:{host}", "", "host", "UNSIGNED-PAYLOAD"]
        )
        scope = "/".join(parts[1:])
        to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            ]
        )
        signing = ("AWS4" + self.key["secretAccessKey"]).encode("utf-8")
        for part in parts[1:]:
            signing = hmac.new(signing, part.encode("utf-8"), hashlib.sha256).digest()
        expected = hmac.new(signing, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, str(params.get("X-Amz-Signature") or "")):
            raise refused
        relative = unquote(path[len(LINK_PATH) + 1 :]) if path.startswith(LINK_PATH + "/") else ""
        bucket, _, key = relative.partition("/")
        if bucket != self.bucket or not key.startswith(EVIDENCE_PREFIX):
            raise refused
        return bucket, key

    def read(self, host: str, path: str, query: list) -> tuple:
        """``(body, content type)`` of the image a link names."""
        bucket, key = self.verify(host, path, query)
        try:
            answer = self.objects.handlers()[("s3", "GetObject")]({"Bucket": bucket, "Key": key})
        except Exception:  # noqa: BLE001 - a missing image is answered as S3 does
            raise EndpointRefused(404, "NoSuchKey") from None
        content_type = answer.get("ContentType") or ""
        if not content_type.startswith("image/"):
            # Evidence is images; the local store may not keep the type it was put with.
            content_type = "image/png" if key.lower().endswith(".png") else "image/jpeg"
        return answer["Body"].read(), content_type


def add_public_routes(app: Any, links: EvidenceLinks, host_names: Callable[[], set]) -> None:
    """The evidence links on the browser-facing app."""
    from aiohttp import web  # noqa: PLC0415

    async def image(request: Any) -> Any:
        host = request.headers.get("Host", "")
        if host not in host_names():
            return web.Response(status=421, text="Misdirected request")
        try:
            body, content_type = links.read(
                host, request.raw_path.split("?", 1)[0], list(request.query.items())
            )
        except EndpointRefused as error:
            return web.Response(status=error.status, text=error.message)
        return web.Response(
            body=body,
            content_type=content_type,
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    app.router.add_get(LINK_PATH + "/{path:.+}", image)


# ── the backends' endpoint ──────────────────────────────────────────────────


class EndpointRefused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class BackendEndpoint:
    """What the backend containers call on the server's internal port."""

    def __init__(
        self,
        *,
        keys: BackendKeys,
        callers: dict,
        dispatcher: Any,
        invoke: Callable[[str, dict], dict],
        objects: Any,
        launcher: LocalVpLauncher,
        recordings_bucket: str,
    ) -> None:
        self.keys = keys
        self.callers = callers
        self.dispatcher = dispatcher
        self.invoke = invoke
        self.objects = objects
        self.launcher = launcher
        self.recordings_bucket = recordings_bucket

    def _signer(self, method: str, url: str, headers: dict, body: bytes, service: str) -> str:
        """The backend that signed the request, or ``EndpointRefused`` (403)."""
        from local_auth import SignatureRejected, verify_sigv4  # noqa: PLC0415

        lowered = {str(k).lower(): v for k, v in headers.items()}
        credential = (lowered.get("authorization") or "").split("Credential=", 1)[-1]
        name, secret = self.keys.caller_for_key(credential.split("/", 1)[0])
        if name is None:
            raise EndpointRefused(403, "The security token included in the request is invalid.")

        class _Key:
            access_key = self.keys.keys[name]["accessKeyId"]
            secret_key = secret
            token = None

        try:
            verify_sigv4(method, url, lowered, body, _Key, service=service)
        except SignatureRejected as rejected:
            LOGGER.info("backend request refused: %s", rejected.reason)
            raise EndpointRefused(403, "The request signature does not match.") from None
        return name

    def lambda_invoke(self, function: str, method: str, url: str, headers: dict, body: bytes):
        """Lambda ``Invoke``: ``(status, headers, body)``."""
        name = self._signer(method, url, headers, body, "lambda")
        backend = BACKENDS[name]
        target = unquote(function)
        if ":function:" in target:
            target = target.split(":function:", 1)[1]
        target = target.split(":", 1)[0]
        if target == backend.api_function:
            try:
                event = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                event = None
            answer = self.dispatcher.handle_backend(event, self.callers[name])
            LOGGER.info(
                json.dumps(
                    {
                        "access": "lma-api",
                        "auth": "backend",
                        "caller": backend.caller,
                        "field": event.get("field") if isinstance(event, dict) else None,
                        "status": answer.get("statusCode"),
                    }
                )
            )
            return 200, {}, json.dumps(answer, default=_plain).encode("utf-8")
        if target in backend.invokes:
            invocation = {k.lower(): v for k, v in headers.items()}.get(
                "x-amz-invocation-type"
            ) or "RequestResponse"
            answer = self.invoke(
                name, {"FunctionName": target, "InvocationType": invocation, "Payload": body}
            )
            extra = (
                {"X-Amz-Function-Error": answer["FunctionError"]}
                if "FunctionError" in answer
                else {}
            )
            return int(answer.get("StatusCode") or 200), extra, answer.get("Payload") or b""
        raise EndpointRefused(403, f"AccessDenied: lambda:InvokeFunction on {target} with this key")

    def s3_put(self, bucket: str, key: str, method: str, url: str, headers: dict, body: bytes):
        """S3 ``PutObject`` of a consent evidence image, for the VP only."""
        name = self._signer(method, url, headers, body, "s3")
        if not BACKENDS[name].stores_evidence or bucket != self.recordings_bucket:
            raise EndpointRefused(403, "Access Denied")
        if not key.startswith(EVIDENCE_PREFIX) or ".." in key.split("/"):
            raise EndpointRefused(403, "Access Denied")
        if len(body) > MAX_EVIDENCE_BYTES:
            raise EndpointRefused(400, "EntityTooLarge")
        lowered = {str(k).lower(): v for k, v in headers.items()}
        answer = self.objects.put(
            {
                "Bucket": bucket,
                "Key": key,
                "Body": body,
                "ContentType": lowered.get("content-type") or "application/octet-stream",
            }
        )
        return 200, {"ETag": answer.get("ETag", "")}, b""

    # The vp containers' launch jobs.

    def launcher_backend(self, headers: dict) -> str:
        lowered = {str(k).lower(): v for k, v in headers.items()}
        authorization = lowered.get("authorization") or ""
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        name = self.keys.backend_for_launcher_token(token)
        if name != "virtual-participant":
            raise EndpointRefused(403, "Forbidden")
        return name

    def claim(self, headers: dict, body: bytes, wait: float = CLAIM_WAIT_SECONDS):
        self.launcher_backend(headers)
        try:
            slot = str((json.loads(body or b"{}") or {}).get("slot") or "")[:64]
        except (ValueError, AttributeError):
            slot = ""
        job = self.launcher.claim(slot or "vp", wait)
        if job is None:
            return 204, {}, b""
        return 200, {}, json.dumps({"jobId": job.job_id, "environment": job.environment}).encode()

    def job_state(self, headers: dict, job_id: str):
        self.launcher_backend(headers)
        state = self.launcher.state(job_id)
        if state is None:
            return 404, {}, json.dumps({"message": "No such job"}).encode()
        return 200, {}, json.dumps({"state": state}).encode()

    def job_done(self, headers: dict, job_id: str, body: bytes):
        self.launcher_backend(headers)
        try:
            outcome = json.loads(body or b"{}") or {}
        except ValueError:
            outcome = {}
        self.launcher.done(job_id, outcome.get("exitCode"), outcome.get("signal"))
        return 200, {}, b"{}"


def _plain(value: Any) -> Any:
    from decimal import Decimal  # noqa: PLC0415

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return str(value)


def add_routes(app: Any, endpoint: BackendEndpoint, recordings_host_suffix: str) -> None:
    """The backend routes on the internal aiohttp app. S3 requests are
    virtual-hosted (``<bucket>.<suffix>``, a network alias of the server)."""
    import asyncio  # noqa: PLC0415

    from aiohttp import web  # noqa: PLC0415

    async def run(work: Callable, *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, work, *args)

    # A claim waits up to CLAIM_WAIT_SECONDS for a job: on threads of its own,
    # so idle containers never hold the threads the API's requests run on.
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    claims = ThreadPoolExecutor(max_workers=MAX_SLOTS, thread_name_prefix="lma-local-claim")

    async def run_claim(*args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(claims, endpoint.claim, *args)

    def respond(answer: tuple) -> Any:
        status, headers, body = answer
        return web.Response(
            status=status, body=body, headers=headers, content_type="application/json"
        )

    def refused(error: EndpointRefused) -> Any:
        return web.json_response({"message": error.message}, status=error.status)

    def browser(request: Any) -> Any:
        if request.headers.get("Origin") is not None:
            return web.Response(status=403, text="Not for browsers")
        return None

    def url_of(request: Any) -> str:
        return f"http://{request.headers.get('Host', '')}{request.raw_path}"

    async def invoke(request: Any) -> Any:
        stop = browser(request)
        if stop:
            return stop
        body = await request.read()
        try:
            return respond(
                await run(
                    endpoint.lambda_invoke,
                    request.match_info["function"],
                    request.method,
                    url_of(request),
                    dict(request.headers),
                    body,
                )
            )
        except EndpointRefused as error:
            return refused(error)

    async def s3_put(request: Any) -> Any:
        stop = browser(request)
        if stop:
            return stop
        host = (request.headers.get("Host") or "").split(":", 1)[0]
        suffix = "." + recordings_host_suffix
        if not host.endswith(suffix):
            return web.Response(status=404)
        body = await request.read()
        try:
            return respond(
                await run(
                    endpoint.s3_put,
                    host[: -len(suffix)],
                    unquote(request.path.lstrip("/")),
                    request.method,
                    url_of(request),
                    dict(request.headers),
                    body,
                )
            )
        except EndpointRefused as error:
            return refused(error)

    async def claim(request: Any) -> Any:
        stop = browser(request)
        if stop:
            return stop
        body = await request.read()
        try:
            return respond(await run_claim(dict(request.headers), body))
        except EndpointRefused as error:
            return refused(error)

    async def state(request: Any) -> Any:
        stop = browser(request)
        if stop:
            return stop
        try:
            return respond(endpoint.job_state(dict(request.headers), request.match_info["job"]))
        except EndpointRefused as error:
            return refused(error)

    async def done(request: Any) -> Any:
        stop = browser(request)
        if stop:
            return stop
        body = await request.read()
        try:
            return respond(
                await run(endpoint.job_done, dict(request.headers), request.match_info["job"], body)
            )
        except EndpointRefused as error:
            return refused(error)

    app.router.add_post("/2015-03-31/functions/{function}/invocations", invoke)
    app.router.add_post("/local-vp/claim", claim)
    app.router.add_get("/local-vp/jobs/{job}", state)
    app.router.add_post("/local-vp/jobs/{job}/done", done)
    app.router.add_put("/{key:.+}", s3_put)


@dataclass
class Installed:
    keys: BackendKeys
    launcher: LocalVpLauncher
    endpoint: BackendEndpoint
    scheduled: ScheduledLaunches
    links: EvidenceLinks


def install(deployment: Any, environ=os.environ) -> Installed:
    """The stand-ins, wired into a ``local_deployment.Deployment``."""
    import boto3  # noqa: PLC0415

    keys = BackendKeys(deployment.state)
    keys.publish(
        {
            "virtual-participant": environ.get("LMA_LOCAL_VP_KEY_DIR", ""),
            "transcriber": environ.get("LMA_LOCAL_TRANSCRIBER_KEY_DIR", ""),
        }
    )
    dynamodb = boto3.resource("dynamodb", region_name=deployment.region)
    vp_table = dynamodb.Table(deployment.tables["VirtualParticipantTable"])

    def mark_failed(vp_id: str, message: str, trigger: str) -> None:
        """FAILED through the API, as the stack's task reaper records a lost
        task, unless the VP recorded how it ended."""
        row = vp_table.get_item(Key={"id": vp_id}).get("Item") or {}
        if not row or row.get("status") in TERMINAL_STATUSES:
            return
        body = json.dumps(
            {
                "arguments": {
                    "input": {
                        "id": vp_id,
                        "status": "FAILED",
                        "errorMessage": message,
                        "endTrigger": trigger,
                    }
                }
            }
        ).encode()
        status, _headers, answer = deployment.api.serve_backend("updateVirtualParticipant", body)
        if status != 200:
            LOGGER.warning("could not mark %s FAILED: %s %s", vp_id, status, answer[:200])

    launcher = LocalVpLauncher(
        region=deployment.region,
        prefix=deployment.prefix,
        registry=dynamodb.Table(deployment.tables["VPTaskRegistry"]),
        mark_failed=mark_failed,
        row_status=lambda vp_id: (vp_table.get_item(Key={"id": vp_id}).get("Item") or {}).get(
            "status"
        ),
        state_file=Path(deployment.state) / "vp-launch-jobs.json",
        enabled=(environ.get("LMA_LOCAL_VP") or "off").strip().lower() == "on",
    )
    deployment.pool.services["vp"] = launcher.serve
    endpoint = BackendEndpoint(
        keys=keys,
        callers=backend_callers(deployment.region),
        dispatcher=deployment.api.dispatcher,
        invoke=lambda caller, arguments: deployment.pool.serve(caller, "invoke", arguments),
        objects=deployment.objects,
        launcher=launcher,
        recordings_bucket=deployment.api.names.get("S3BucketName")
        or f"{deployment.prefix}-recordings",
    )
    scheduled = ScheduledLaunches(vp_table, launcher)
    start_background(launcher, scheduled)
    links = EvidenceLinks(deployment.state, deployment.objects, endpoint.recordings_bucket)
    resolver = deployment.pool.specs.get(CONSENT_RESOLVER)
    if resolver is not None:
        # Before its process starts: functions start on their first invocation.
        resolver["environment"].update(links.resolver_environment(deployment.browser_port))
        resolver["unset"] = sorted(
            set(resolver.get("unset") or []) | {"AWS_SESSION_TOKEN", "AWS_PROFILE"}
        )
    return Installed(
        keys=keys, launcher=launcher, endpoint=endpoint, scheduled=scheduled, links=links
    )


def start_background(launcher: LocalVpLauncher, scheduled: ScheduledLaunches | None) -> None:
    """The lost-container sweep and the scheduled launches, every 30 seconds."""

    def loop() -> None:
        while True:
            time.sleep(SCHEDULE_SCAN_SECONDS)
            try:
                launcher.sweep()
                if scheduled is not None:
                    scheduled.run_once()
            except Exception:  # noqa: BLE001 - tried again on the next pass
                LOGGER.exception("the Virtual Participant background pass failed")

    threading.Thread(target=loop, name="lma-local-vp", daemon=True).start()


__all__ = [
    "BACKENDS",
    "BackendEndpoint",
    "BackendKeys",
    "LaunchRefused",
    "LocalVpLauncher",
    "ScheduledLaunches",
    "EvidenceLinks",
    "add_public_routes",
    "add_routes",
    "install",
    "backend_callers",
    "start_background",
]
