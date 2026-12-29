# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of the local deployment's Virtual Participant stand-ins
(``local_vp``): the launch path, the backend endpoint and its keys, and the
compose service. No AWS and no Docker."""

from __future__ import annotations

import hashlib
import json
import stat
import sys
import time
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import local_objects  # noqa: E402
import local_vp  # noqa: E402
import templates  # noqa: E402
import workers  # noqa: E402

sys.path.insert(0, str(templates.CONFIGURATION_LAYER))

REGION = "us-east-1"
STATE_MACHINE = (
    f"arn:aws:states:{REGION}:000000000000:stateMachine:lma-local-LMAVirtualParticipantScheduler"
)
COMPOSE = HERE.parents[1] / "local-deployment" / "docker-compose.yml"


class FakeRegistry:
    def __init__(self) -> None:
        self.items: dict = {}

    def put_item(self, Item: dict) -> None:  # noqa: N803
        self.items[Item["vpId"]] = dict(Item)

    def delete_item(self, Key: dict, ConditionExpression: str, ExpressionAttributeValues: dict):  # noqa: N803
        item = self.items.get(Key["vpId"])
        if item and item["taskArn"] == ExpressionAttributeValues[":task"]:
            del self.items[Key["vpId"]]
        else:
            raise RuntimeError("ConditionalCheckFailedException")


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_launcher(clock=None):
    failed: list = []
    registry = FakeRegistry()
    launcher = local_vp.LocalVpLauncher(
        region=REGION,
        prefix="lma-local",
        registry=registry,
        mark_failed=lambda vp_id, message, trigger: failed.append((vp_id, trigger)),
        clock=clock or time.time,
    )
    return launcher, registry, failed


def launch_input(vp_id: str = "vp-1", **data) -> dict:
    return {
        "stateMachineArn": STATE_MACHINE,
        "input": json.dumps(
            {
                "apiInfo": {"httpMethod": "POST"},
                "data": {
                    "meetingPlatform": "TEAMS",
                    "meetingID": "https://teams.microsoft.com/meet/123",
                    "meetingName": "Weekly",
                    "meetingTime": "",
                    "userName": "admin",
                    "virtualParticipantId": vp_id,
                    "userSub": "sub-1",
                    "enableVideoRecording": "true",
                    "accessToken": "should-not-pass",
                    "idToken": "should-not-pass",
                    "rereshToken": "should-not-pass",
                    "userZoomSub": "sub-1",
                    "launchToken": vp_id,
                    **data,
                },
            }
        ),
    }


def start(launcher, **params) -> dict:
    return launcher.serve(
        local_vp.MANAGER_FUNCTION,
        {"operation": "stepfunctions.StartExecution", "params": launch_input(**params)},
    )


# ── launching and stopping ──────────────────────────────────────────────────


def test_only_the_manager_may_launch_or_stop_virtual_participants() -> None:
    launcher, _registry, _failed = make_launcher()
    for caller in ("MeetingConsentResolverFunction", "CallEventProcessorFunction", ""):
        with pytest.raises(PermissionError):
            launcher.serve(
                caller, {"operation": "stepfunctions.StartExecution", "params": launch_input()}
            )
    assert launcher.queue == []


def test_a_launch_for_another_state_machine_or_without_a_vp_is_refused() -> None:
    launcher, _registry, _failed = make_launcher()
    other = launch_input()
    other["stateMachineArn"] = STATE_MACHINE.replace("lma-local", "other")
    with pytest.raises(local_vp.LaunchRefused):
        launcher.start_execution(other)
    with pytest.raises(local_vp.LaunchRefused):
        launcher.start_execution(launch_input(vp_id=""))
    with pytest.raises(local_vp.LaunchRefused):
        launcher.serve(local_vp.MANAGER_FUNCTION, {"operation": "ecs.RunTask", "params": {}})


def test_a_launch_is_recorded_in_the_registry_and_claimed_by_one_container_only() -> None:
    launcher, registry, _failed = make_launcher()
    answer = start(launcher)
    assert answer["executionArn"].startswith(f"arn:aws:states:{REGION}:000000000000:execution:")
    entry = registry.items["vp-1"]
    assert entry["taskArn"].startswith(f"arn:aws:ecs:{REGION}:000000000000:task/lma-local/")
    assert entry["clusterArn"] == launcher.cluster_arn
    job = launcher.claim("vp-a", wait=0)
    assert job is not None and job.state == "RUNNING"
    assert launcher.claim("vp-b", wait=0) is None


def test_a_launch_carries_no_cognito_token_stored_zoom_account_or_video_recording() -> None:
    launcher, _registry, _failed = make_launcher()
    start(launcher)
    environment = launcher.claim("vp-a", wait=0).environment
    assert environment["USER_ACCESS_TOKEN"] == ""
    assert environment["USER_ID_TOKEN"] == ""
    assert environment["USER_REFRESH_TOKEN"] == ""
    assert environment["ZOOM_CREDENTIALS_SECRET_NAME"] == ""
    assert environment["ENABLE_VIDEO_RECORDING"] == "false"
    assert environment["VIRTUAL_PARTICIPANT_ID"] == "vp-1"
    assert environment["MEETING_PLATFORM"] == "TEAMS"
    assert "MEETING_TIME" not in environment


def test_stopping_a_queued_launch_removes_it_before_a_container_claims_it() -> None:
    launcher, registry, _failed = make_launcher()
    start(launcher)
    task = registry.items["vp-1"]["taskArn"]
    stopped = launcher.serve(
        local_vp.MANAGER_FUNCTION,
        {"operation": "ecs.StopTask", "params": {"cluster": "c", "task": task, "reason": "user"}},
    )
    assert stopped["task"]["lastStatus"] == "STOPPED"
    assert launcher.claim("vp-a", wait=0) is None


def test_stopping_a_running_launch_tells_its_container_to_stop_and_frees_the_registry() -> None:
    launcher, registry, failed = make_launcher()
    start(launcher)
    job = launcher.claim("vp-a", wait=0)
    assert launcher.state(job.job_id) == "run"
    launcher.stop_task({"task": registry.items["vp-1"]["taskArn"]})
    assert launcher.state(job.job_id) == "stop"
    described = launcher.describe_tasks({"tasks": [launcher.task_arn(job)]})
    assert described["tasks"][0]["desiredStatus"] == "STOPPED"
    launcher.done(job.job_id, 0, None)
    assert "vp-1" not in registry.items
    assert launcher.state(job.job_id) is None
    assert failed == [], "a VP that was asked to stop is not marked failed"


def test_describe_tasks_reports_an_unknown_task_as_missing() -> None:
    launcher, _registry, _failed = make_launcher()
    answer = launcher.describe_tasks({"tasks": ["arn:aws:ecs:x:000000000000:task/lma-local/nope"]})
    assert answer == {
        "tasks": [],
        "failures": [
            {"arn": "arn:aws:ecs:x:000000000000:task/lma-local/nope", "reason": "MISSING"}
        ],
    }


def test_a_vp_that_exits_with_an_error_unasked_is_marked_failed() -> None:
    launcher, _registry, failed = make_launcher()
    start(launcher)
    job = launcher.claim("vp-a", wait=0)
    launcher.done(job.job_id, 1, None)
    assert failed == [("vp-1", "local:container-exited")]


def test_a_vp_that_exits_cleanly_is_left_as_it_recorded_itself() -> None:
    launcher, _registry, failed = make_launcher()
    start(launcher)
    job = launcher.claim("vp-a", wait=0)
    launcher.done(job.job_id, 0, None)
    assert failed == []


def test_a_container_that_stops_reporting_is_marked_failed_once() -> None:
    clock = Clock()
    launcher, registry, failed = make_launcher(clock)
    start(launcher)
    job = launcher.claim("vp-a", wait=0)
    clock.now += local_vp.LOST_AFTER_SECONDS - 1
    launcher.sweep()
    assert failed == []
    clock.now += 2
    launcher.sweep()
    launcher.sweep()
    assert failed == [("vp-1", "local:container-lost")]
    assert "vp-1" not in registry.items
    assert launcher.state(job.job_id) is None


class FakeVpTable:
    def __init__(self, rows: list) -> None:
        self.rows = {row["id"]: row for row in rows}

    def scan(self, **_arguments) -> dict:
        # The filter's meaning, without boto3's expression evaluation.
        return {"Items": [dict(r) for r in self.rows.values()]}

    def update_item(self, Key: dict, **_arguments) -> None:  # noqa: N803
        row = self.rows[Key["id"]]
        if row.get("localLaunchedAt") or row.get("status") != "SCHEDULED":
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        row["localLaunchedAt"] = "now"


def test_a_scheduled_vp_is_launched_once_with_its_meeting_time() -> None:
    launcher, _registry, _failed = make_launcher()
    table = FakeVpTable(
        [
            {
                "id": "vp-s",
                "status": "SCHEDULED",
                "isScheduled": True,
                "meetingTime": 2_000_000,
                "meetingPlatform": "ZOOM",
                "meetingId": "123",
                "owner": "admin",
            }
        ]
    )
    scheduled = local_vp.ScheduledLaunches(table, launcher, clock=lambda: 2_000_000 - 100)
    assert scheduled.run_once() == 1
    assert scheduled.run_once() == 0
    job = launcher.claim("vp-a", wait=0)
    assert job.environment["MEETING_TIME"] == "2000000"
    assert job.environment["MEETING_PLATFORM"] == "ZOOM"


# ── the backends' keys and endpoint ─────────────────────────────────────────


def test_backend_keys_are_kept_by_the_server_and_published_to_their_container_only(
    tmp_path,
) -> None:
    keys = local_vp.BackendKeys(tmp_path / "state")
    assert stat.S_IMODE((tmp_path / "state" / "backend-keys.json").stat().st_mode) == 0o600
    keys.publish({"virtual-participant": str(tmp_path / "vp"), "transcriber": ""})
    published = json.loads((tmp_path / "vp" / "credentials.json").read_text())
    assert published == keys.keys["virtual-participant"]
    assert not (tmp_path / "transcriber").exists()
    again = local_vp.BackendKeys(tmp_path / "state")
    assert again.keys == keys.keys, "the keys outlive a restart of the server"
    assert keys.keys["virtual-participant"] != keys.keys["transcriber"]


def test_backend_callers_take_identity_and_field_lists_from_the_api_template() -> None:
    callers = local_vp.backend_callers(REGION)
    vp = callers["virtual-participant"]
    assert (
        vp.user_arn
        == "arn:aws:sts::000000000000:assumed-role/lma-local-backend/virtual-participant"
    )
    assert vp.admits("updateVirtualParticipant")
    assert vp.admits("addMeetingConsentEvidence")
    assert not vp.admits("reopenMeeting")
    assert not vp.admits("rejoinVirtualParticipant")
    transcriber = callers["transcriber"]
    assert transcriber.admits("startMeetingConsent")
    assert not transcriber.admits("updateVirtualParticipant")


class FakeDispatcher:
    def handle_backend(self, event, caller) -> dict:
        return {"statusCode": 200, "body": json.dumps({"caller": caller.name, "event": event})}


def _signed(service: str, url: str, body: bytes, key: dict, region: str = REGION) -> dict:
    from botocore.auth import S3SigV4Auth, SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    headers = {"Content-Type": "application/json"}
    if service == "s3":
        headers["X-Amz-Content-SHA256"] = hashlib.sha256(body).hexdigest()
    request = AWSRequest(
        method="POST" if service == "lambda" else "PUT", url=url, data=body, headers=headers
    )
    signer = S3SigV4Auth if service == "s3" else SigV4Auth
    signer(Credentials(key["accessKeyId"], key["secretAccessKey"]), service, region).add_auth(
        request
    )
    out = dict(request.headers.items())
    out["Host"] = url.split("/")[2]
    return out


def make_endpoint(tmp_path):
    keys = local_vp.BackendKeys(tmp_path / "state")
    launcher, _registry, _failed = make_launcher()
    invoked: list = []
    endpoint = local_vp.BackendEndpoint(
        keys=keys,
        callers=local_vp.backend_callers(REGION),
        dispatcher=FakeDispatcher(),
        invoke=lambda caller, arguments: (
            invoked.append((caller, arguments["FunctionName"]))
            or {"StatusCode": 200, "Payload": b'{"ok": true}'}
        ),
        objects=local_objects.LocalObjectStore(tmp_path / "objects"),
        launcher=launcher,
        recordings_bucket="lma-local-recordings",
    )
    return endpoint, keys, launcher, invoked


def _invoke(endpoint, keys, signer: str, function: str, body: bytes = b'{"field": "getCall"}'):
    path = f"/2015-03-31/functions/{function}/invocations"
    url = f"http://lma:8788{path}"
    headers = _signed("lambda", url, body, keys.keys[signer])
    return endpoint.lambda_invoke(function, "POST", url, headers, body)


def test_each_backend_key_is_accepted_as_its_own_caller_only(tmp_path) -> None:
    endpoint, keys, _launcher, _invoked = make_endpoint(tmp_path)
    vp_arn = "arn:aws:lambda:us-east-1:000000000000:function:VirtualParticipantBackendApiFunction"
    status, _headers, body = _invoke(endpoint, keys, "virtual-participant", vp_arn)
    assert status == 200
    assert json.loads(json.loads(body)["body"])["caller"] == "virtual-participant"
    status, _headers, body = _invoke(endpoint, keys, "transcriber", "TranscriberBackendApiFunction")
    assert json.loads(json.loads(body)["body"])["caller"] == "transcriber"
    with pytest.raises(local_vp.EndpointRefused) as refused:
        _invoke(endpoint, keys, "transcriber", vp_arn)
    assert refused.value.status == 403


def test_an_unsigned_or_wrongly_signed_invocation_is_refused(tmp_path) -> None:
    endpoint, keys, _launcher, _invoked = make_endpoint(tmp_path)
    url = "http://lma:8788/2015-03-31/functions/VirtualParticipantBackendApiFunction/invocations"
    with pytest.raises(local_vp.EndpointRefused):
        endpoint.lambda_invoke(
            "VirtualParticipantBackendApiFunction", "POST", url, {"Host": "lma:8788"}, b"{}"
        )
    forged = dict(keys.keys["virtual-participant"], secretAccessKey="not-the-secret")
    headers = _signed("lambda", url, b"{}", forged)
    with pytest.raises(local_vp.EndpointRefused):
        endpoint.lambda_invoke("VirtualParticipantBackendApiFunction", "POST", url, headers, b"{}")
    headers = _signed("lambda", url, b"{}", keys.keys["virtual-participant"])
    with pytest.raises(local_vp.EndpointRefused):
        endpoint.lambda_invoke(
            "VirtualParticipantBackendApiFunction", "POST", url, headers, b'{"field": "x"}'
        )


def test_the_vp_may_invoke_the_meeting_assistant_and_no_other_function(tmp_path) -> None:
    endpoint, keys, _launcher, invoked = make_endpoint(tmp_path)
    status, _headers, _body = _invoke(
        endpoint, keys, "virtual-participant", "StrandsMeetingAssistFunction"
    )
    assert status == 200 and invoked == [("virtual-participant", "StrandsMeetingAssistFunction")]
    for function in ("VirtualParticipantManagerFunction", "TranscriberBackendApiFunction"):
        with pytest.raises(local_vp.EndpointRefused):
            _invoke(endpoint, keys, "virtual-participant", function)


def _put(endpoint, keys, signer: str, bucket: str, key: str, body: bytes = b"\xff\xd8jpeg"):
    url = f"http://{bucket}.lma:8788/{key}"
    headers = _signed("s3", url, body, keys.keys[signer])
    return endpoint.s3_put(bucket, key, "PUT", url, headers, body)


def test_the_vp_may_store_consent_evidence_and_nothing_else(tmp_path) -> None:
    endpoint, keys, _launcher, _invoked = make_endpoint(tmp_path)
    key = "lma-consent-evidence/call-1/2026-12-28T00-00-00Z-chat.jpg"
    status, _headers, _body = _put(
        endpoint, keys, "virtual-participant", "lma-local-recordings", key
    )
    assert status == 200
    stored = endpoint.objects.handlers()[("s3", "GetObject")](
        {"Bucket": "lma-local-recordings", "Key": key}
    )
    assert stored["Body"].read() == b"\xff\xd8jpeg"
    refusals = [
        ("virtual-participant", "lma-local-recordings", "lma-audio-recordings/call-1.wav"),
        ("virtual-participant", "lma-local-recordings", "lma-consent-evidence/../x.jpg"),
        ("virtual-participant", "another-bucket", key),
        ("transcriber", "lma-local-recordings", key),
    ]
    for signer, bucket, object_key in refusals:
        with pytest.raises(local_vp.EndpointRefused):
            _put(endpoint, keys, signer, bucket, object_key)


def test_a_stored_image_must_be_the_body_that_was_signed(tmp_path) -> None:
    endpoint, keys, _launcher, _invoked = make_endpoint(tmp_path)
    key = "lma-consent-evidence/call-1/x.jpg"
    url = f"http://lma-local-recordings.lma:8788/{key}"
    headers = _signed("s3", url, b"signed body", keys.keys["virtual-participant"])
    with pytest.raises(local_vp.EndpointRefused):
        endpoint.s3_put("lma-local-recordings", key, "PUT", url, headers, b"another body")


def test_launch_jobs_are_given_to_the_vp_launcher_token_only(tmp_path) -> None:
    endpoint, keys, launcher, _invoked = make_endpoint(tmp_path)
    start(launcher)
    for token in ("", "wrong", keys.keys["transcriber"]["launcherToken"]):
        with pytest.raises(local_vp.EndpointRefused):
            endpoint.claim({"Authorization": f"Bearer {token}"}, b"{}", wait=0)
    bearer = {"Authorization": f"Bearer {keys.keys['virtual-participant']['launcherToken']}"}
    status, _headers, body = endpoint.claim(bearer, b'{"slot": "vp-1"}', wait=0)
    job = json.loads(body)
    assert status == 200 and job["environment"]["VIRTUAL_PARTICIPANT_ID"] == "vp-1"
    assert endpoint.job_state(bearer, job["jobId"])[0] == 200
    assert endpoint.job_state(bearer, "unknown")[0] == 404
    assert endpoint.claim(bearer, b"{}", wait=0)[0] == 204


# ── the functions' side ─────────────────────────────────────────────────────


class FakeChannel:
    def __init__(self) -> None:
        self.calls: list = []

    def call(self, kind: str, arguments: dict, timeout=None):
        self.calls.append((kind, arguments))
        return {"ok": True}


def test_the_managers_launch_calls_are_carried_to_the_server() -> None:
    channel = FakeChannel()
    handlers = workers.child_handlers(channel, REGION)
    for service, operation in workers.VP_OPERATIONS:
        handlers[(service, operation)]({"x": 1})
    assert [arguments["operation"] for _kind, arguments in channel.calls] == [
        "stepfunctions.StartExecution",
        "ecs.StopTask",
        "ecs.DescribeTasks",
        "scheduler.DeleteSchedule",
    ]
    assert {kind for kind, _arguments in channel.calls} == {"vp"}


def test_the_manager_is_given_the_local_launchers_state_machine() -> None:
    found = templates.functions()["VirtualParticipantManagerFunction"]["environment"]
    names = {"AWS::Region": REGION, "AWS::AccountId": "000000000000", "AWS::Partition": "aws"}
    names["LMAStackName"] = "lma-local"
    assert templates.resolve(found["VP_STATE_MACHINE_ARN"], names) == STATE_MACHINE


# ── the compose service ─────────────────────────────────────────────────────


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def test_the_vp_publishes_no_port_and_gets_no_docker_socket_or_aws_credentials() -> None:
    services = _services()
    vp = services["vp"]
    assert not vp.get("ports")
    assert not vp.get("network_mode")
    assert not vp.get("privileged")
    for service in services.values():
        for volume in service.get("volumes") or []:
            assert "docker.sock" not in str(volume)
    assert vp["environment"]["AWS_ACCESS_KEY_ID"] == "lmalocal"
    assert "AWS_PROFILE" not in vp["environment"]
    assert vp["volumes"] == ["vp-api:/run/lma-local-vp:ro"]


def test_the_vp_image_is_built_with_its_deploy_time_components_installed() -> None:
    # A stack's ImageBootstrap adds ffmpeg, the browser and the meeting SDKs to an
    # image built with LMA_DEPLOY_TIME_COMPONENTS=omit; a clone's local deployment
    # has no ImageBootstrap, so its build installs them.
    build = _services()["vp"]["build"]
    assert build["args"]["LMA_DEPLOY_TIME_COMPONENTS"] == "install"
    dockerfile = (
        COMPOSE.parents[1] / "lma-virtual-participant-stack" / "backend" / "Dockerfile"
    ).read_text()
    assert "ARG LMA_DEPLOY_TIME_COMPONENTS=install" in dockerfile


def test_every_aws_call_of_the_vp_goes_to_the_deployment() -> None:
    environment = _services()["vp"]["environment"]
    endpoints = {k: v for k, v in environment.items() if k.startswith("AWS_ENDPOINT_URL")}
    assert "AWS_ENDPOINT_URL" in endpoints
    for name, url in endpoints.items():
        host = url.split("://", 1)[1].split(":", 1)[0]
        assert "." not in host, f"{name} names {url}, which is not on the deployment's network"


def test_each_backend_mounts_its_own_key_only() -> None:
    services = _services()
    assert "transcriber-api:/run/lma-local-api:ro" in services["transcriber"]["volumes"]
    assert not any("vp-api" in str(v) for v in services["transcriber"]["volumes"])
    assert not any("transcriber-api" in str(v) for v in services["vp"]["volumes"])
    lma = services["lma"]
    assert {"vp-api:/data/vp-api", "transcriber-api:/data/transcriber-api"} <= set(lma["volumes"])
    assert lma["environment"]["LMA_LOCAL_VP_KEY_DIR"] == "/data/vp-api"


def test_the_vp_restarts_from_empty_temporary_directories() -> None:
    vp = _services()["vp"]
    assert vp["restart"] == "unless-stopped"
    mounts = {entry.split(":", 1)[0] for entry in vp["tmpfs"]}
    assert {"/tmp", "/srv/cloakbrowser-profiles"} <= mounts
    assert vp["init"] is True


# ── evidence links ──────────────────────────────────────────────────────────


def _link(links, key: str, port: int = 8787, seconds: int = 300) -> str:
    import boto3
    from botocore.config import Config

    environment = links.resolver_environment(port)
    client = boto3.session.Session(
        aws_access_key_id=environment["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=environment["AWS_SECRET_ACCESS_KEY"],
    ).client(
        "s3",
        region_name=REGION,
        endpoint_url=environment["AWS_ENDPOINT_URL_S3"],
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )
    return client.generate_presigned_url(
        "get_object", Params={"Bucket": "lma-local-recordings", "Key": key}, ExpiresIn=seconds
    )


def _open(links, url: str, now=None) -> tuple:
    from urllib.parse import parse_qsl, urlsplit

    parts = urlsplit(url)
    return links.verify(parts.netloc, parts.path, parse_qsl(parts.query), now=now)


def test_evidence_links_signed_for_the_resolver_open_only_their_own_image(tmp_path) -> None:
    objects = local_objects.LocalObjectStore(tmp_path / "objects")
    links = local_vp.EvidenceLinks(tmp_path, objects, "lma-local-recordings")
    key = "lma-consent-evidence/call_1/2026-chat.jpg"
    url = _link(links, key)
    assert url.startswith("http://127.0.0.1:8787/local/objects/lma-local-recordings/")
    assert _open(links, url) == ("lma-local-recordings", key)
    with pytest.raises(local_vp.EndpointRefused):
        _open(links, url.replace("2026-chat.jpg", "2026-other.jpg"))
    with pytest.raises(local_vp.EndpointRefused):
        _open(links, url.replace("127.0.0.1:8787", "127.0.0.1:9999"))
    with pytest.raises(local_vp.EndpointRefused):
        _open(links, url, now=time.time() + 301)
    with pytest.raises(local_vp.EndpointRefused):
        _open(links, _link(links, "lma-audio-recordings/call_1.wav"))
    other = local_vp.EvidenceLinks(tmp_path / "other", objects, "lma-local-recordings")
    with pytest.raises(local_vp.EndpointRefused):
        _open(other, url)


def test_the_consent_resolver_signs_links_with_the_link_key_only(tmp_path) -> None:
    links = local_vp.EvidenceLinks(tmp_path, None, "b")
    environment = links.resolver_environment(8787)
    assert environment["AWS_ENDPOINT_URL_S3"] == "http://127.0.0.1:8787/local/objects"
    assert environment["AWS_ACCESS_KEY_ID"].startswith("LMALOCALLINK")
    assert stat.S_IMODE((tmp_path / "evidence-link-key.json").stat().st_mode) == 0o600


# ── restarts, cancellations and late launches ───────────────────────────────


def test_launches_outlive_a_restart_of_the_server(tmp_path) -> None:
    state = tmp_path / "jobs.json"
    registry = FakeRegistry()
    first = local_vp.LocalVpLauncher(
        region=REGION,
        prefix="lma-local",
        registry=registry,
        mark_failed=lambda *a: None,
        state_file=state,
    )
    start(first)
    running = first.claim("vp-a", wait=0)
    start(first, vp_id="vp-2")
    second = local_vp.LocalVpLauncher(
        region=REGION,
        prefix="lma-local",
        registry=registry,
        mark_failed=lambda *a: None,
        state_file=state,
    )
    assert second.state(running.job_id) == "run", "the meeting under way goes on"
    waiting = second.claim("vp-b", wait=0)
    assert waiting.vp_id == "vp-2", "the launch waiting for a container is kept"
    second.stop_task({"task": second.task_arn(running)})
    assert second.state(running.job_id) == "stop"


def test_a_launch_whose_vp_has_ended_is_not_started() -> None:
    statuses = {"vp-1": "CANCELLED", "vp-2": "INITIALIZING"}
    launcher = local_vp.LocalVpLauncher(
        region=REGION,
        prefix="lma-local",
        registry=FakeRegistry(),
        mark_failed=lambda *a: None,
        row_status=statuses.get,
    )
    start(launcher)
    start(launcher, vp_id="vp-2")
    assert launcher.claim("vp-a", wait=0).vp_id == "vp-2"
    assert launcher.claim("vp-a", wait=0) is None


def test_cancelling_a_scheduled_vp_drops_or_stops_its_launch() -> None:
    launcher, _registry, failed = make_launcher()
    start(launcher, vp_id="vp-q")
    start(launcher, vp_id="vp-r")
    running = launcher.claim("vp-a", wait=0)
    assert running.vp_id == "vp-q"
    for vp_id in ("vp-q", "vp-r"):
        launcher.serve(
            local_vp.MANAGER_FUNCTION,
            {"operation": "scheduler.DeleteSchedule", "params": {"GroupName": "g", "Name": vp_id}},
        )
    assert launcher.state(running.job_id) == "stop", "the one a container holds is stopped"
    assert launcher.claim("vp-b", wait=0) is None, "the queued one is dropped"
    launcher.done(running.job_id, 0, None)
    assert failed == []


def test_a_scheduled_vp_long_past_its_meeting_is_marked_failed_not_launched() -> None:
    launcher, _registry, failed = make_launcher()
    now = 2_000_000
    table = FakeVpTable(
        [
            {
                "id": "late",
                "status": "SCHEDULED",
                "isScheduled": True,
                "meetingTime": now - local_vp.MISSED_AFTER_SECONDS - 1,
                "meetingPlatform": "ZOOM",
            },
            {
                "id": "soon",
                "status": "SCHEDULED",
                "isScheduled": True,
                "meetingTime": now + 60,
                "meetingPlatform": "ZOOM",
            },
        ]
    )
    scheduled = local_vp.ScheduledLaunches(table, launcher, clock=lambda: now)
    assert scheduled.run_once() == 1
    assert failed == [("late", "local:schedule-missed")]
    assert launcher.claim("vp-a", wait=0).vp_id == "soon"
    assert scheduled.run_once() == 0 and len(failed) == 1, "each row is handled once"


def test_a_launch_is_refused_when_no_vp_container_runs() -> None:
    launcher = local_vp.LocalVpLauncher(
        region=REGION,
        prefix="lma-local",
        registry=FakeRegistry(),
        mark_failed=lambda *a: None,
        enabled=False,
    )
    with pytest.raises(local_vp.LaunchRefused, match="LMA_LOCAL_VP=off"):
        start(launcher)
    assert launcher.queue == []
    table = FakeVpTable([{"id": "s", "status": "SCHEDULED", "isScheduled": True, "meetingTime": 1}])
    assert local_vp.ScheduledLaunches(table, launcher, clock=lambda: 1).run_once() == 0
    assert "localLaunchedAt" not in table.rows["s"]


def test_a_launch_no_container_takes_is_given_up_as_failed() -> None:
    clock = Clock()
    launcher, registry, failed = make_launcher(clock)
    start(launcher)
    clock.now += local_vp.PENDING_LIMIT_SECONDS + 1
    launcher.sweep()
    assert failed == [("vp-1", "local:no-free-container")]
    assert launcher.claim("vp-a", wait=0) is None
    assert "vp-1" not in registry.items
