# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The remote image builder: a publish-time image build in AWS CodeBuild."""

import hashlib
import io
import json
import tarfile

import pytest
from botocore.exceptions import ClientError
from lma_sdk._core import images
from lma_sdk._core import remote_image_builder as remote

ACCOUNT = "123456789012"


def _error(code, message="no"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


def _spec(tmp_path, dockerfile="FROM scratch\nCOPY . /srv\n"):
    context = tmp_path / "ctx"
    (context / "src").mkdir(parents=True)
    (context / "node_modules").mkdir()
    (context / "node_modules" / "big.js").write_text("x")
    (context / "Dockerfile").write_text(dockerfile)
    (context / "src" / "app.js").write_text("console.log(1)\n")
    (context / "run.sh").write_text("#!/bin/sh\n")
    (context / "run.sh").chmod(0o755)
    return images.ImageSpec(
        "virtual-participant",
        context,
        "linux/amd64",
        build_args={"BUILD_SOURCE": "publish"},
    )


class FakeSts:
    def get_caller_identity(self):
        return {"Arn": f"arn:aws:iam::{ACCOUNT}:user/publisher"}


class FakeLogs:
    def __init__(self, exists=False, tags=None):
        self.exists = exists
        self.tags = tags if tags is not None else {}
        self.events = []
        self.created = []

    def create_log_group(self, logGroupName, tags):
        if self.exists:
            raise _error("ResourceAlreadyExistsException")
        self.exists = True
        self.tags = dict(tags)
        self.created.append(logGroupName)

    def list_tags_for_resource(self, resourceArn):
        return {"tags": self.tags}

    def put_retention_policy(self, **kwargs):
        self.retention = kwargs

    def get_paginator(self, name):
        events = self.events

        class Paginator:
            def paginate(self, **kwargs):
                return [{"events": list(events)}]

        return Paginator()


class FakeIam:
    def __init__(self, role=None):
        self.role = role
        self.policies = {}

    def get_role(self, RoleName):
        if self.role is None:
            raise _error("NoSuchEntity")
        return {"Role": self.role}

    def create_role(self, RoleName, **kwargs):
        self.role = {
            "Arn": f"arn:aws:iam::{ACCOUNT}:role/{RoleName}",
            "Tags": kwargs["Tags"],
        }
        self.trust = json.loads(kwargs["AssumeRolePolicyDocument"])
        return {"Role": self.role}

    def update_assume_role_policy(self, **kwargs):
        self.trust = json.loads(kwargs["PolicyDocument"])

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.policies[PolicyName] = json.loads(PolicyDocument)


class FakeCodeBuild:
    def __init__(
        self, s3, logs, status="SUCCEEDED", project=None, tar=b"oci tarball bytes"
    ):
        self.s3 = s3
        self.logs = logs
        self.status = status
        self.project = project
        self.tar = tar
        self.started = []
        self.stopped = []
        self.polls = 0

    def batch_get_projects(self, names):
        return {"projects": [self.project] if self.project else []}

    def create_project(self, **definition):
        self.project = definition
        self.project["tags"] = definition["tags"]

    def update_project(self, **definition):
        self.updated = definition

    def start_build(self, projectName, environmentVariablesOverride):
        env = {e["name"]: e["value"] for e in environmentVariablesOverride}
        self.started.append(env)
        # The build: read its input, check it, and write the result it would write.
        key = env["LMA_INPUT_URI"].split("/", 3)[3]
        data = self.s3.objects[key]
        assert hashlib.sha256(data).hexdigest() == env["LMA_INPUT_SHA256"]
        output = env["LMA_OUTPUT_URI"].split("/", 3)[3]
        if self.status == "SUCCEEDED":
            self.s3.objects[f"{output}/image.oci.tar"] = self.tar
            self.s3.objects[f"{output}/result.json"] = json.dumps(
                {
                    "schemaVersion": 1,
                    "tarSha256": hashlib.sha256(self.tar).hexdigest(),
                    "tarBytes": len(self.tar),
                }
            ).encode()
        self.logs.events.append(
            {"eventId": "1", "timestamp": 1, "message": "Step 1/9 : FROM scratch\n"}
        )
        return {"build": {"id": "lma-publish-images:1"}}

    def batch_get_builds(self, ids):
        self.polls += 1
        complete = self.polls >= 2
        return {
            "builds": [
                {
                    "id": ids[0],
                    "buildComplete": complete,
                    "buildStatus": self.status if complete else "IN_PROGRESS",
                    "logs": {
                        "groupName": "/aws/codebuild/lma-publish-images",
                        "streamName": "s1",
                    },
                    "phases": [
                        {
                            "phaseType": "BUILD",
                            "phaseStatus": "FAILED"
                            if self.status != "SUCCEEDED"
                            else "SUCCEEDED",
                        }
                    ],
                }
            ]
        }

    def stop_build(self, id):
        self.stopped.append(id)


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.deleted = []

    def upload_file(self, path, bucket, key, **kwargs):
        with open(path, "rb") as handle:
            self.objects[key] = handle.read()

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def download_file(self, bucket, key, path, **kwargs):
        with open(path, "wb") as handle:
            handle.write(self.objects[key])

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.deleted.append(item["Key"])
            self.objects.pop(item["Key"], None)


def _builder(
    status="SUCCEEDED",
    logs=None,
    iam=None,
    project=None,
    environ=None,
    tar=b"oci tarball bytes",
):
    s3 = FakeS3()
    logs = logs or FakeLogs()
    codebuild = FakeCodeBuild(s3, logs, status=status, project=project, tar=tar)
    iam = iam or FakeIam()
    lines = []
    builder = remote.CodeBuildImageBuilder(
        "us-west-2",
        "lma-artifacts-us-west-2",
        clients={
            "sts": FakeSts(),
            "logs": logs,
            "iam": iam,
            "codebuild": codebuild,
            "s3": s3,
        },
        environ=environ or {},
        log=lines.append,
        sleep=lambda _s: None,
    )
    return builder, s3, codebuild, iam, logs, lines


def test_a_build_creates_the_builder_runs_once_and_returns_the_checked_tarball(
    tmp_path,
):
    builder, s3, codebuild, iam, logs, lines = _builder()
    out = tmp_path / "image.tar"

    builder(_spec(tmp_path), out, False)

    assert out.read_bytes() == b"oci tarball bytes"
    assert len(codebuild.started) == 1
    project = codebuild.project
    assert project["environment"]["type"] == "LINUX_CONTAINER"
    assert project["environment"]["privilegedMode"] is True
    assert {"key": remote.TAG_KEY, "value": "lma-publish-images"} in project["tags"]
    assert logs.created == ["/aws/codebuild/lma-publish-images"]
    # The role: assumable only by CodeBuild for this project, and only its prefix.
    statement = iam.trust["Statement"][0]
    assert statement["Principal"] == {"Service": "codebuild.amazonaws.com"}
    assert statement["Condition"]["ArnLike"]["aws:SourceArn"].endswith(
        ":project/lma-publish-images"
    )
    staging = iam.policies[builder.staging_policy_name()]["Statement"]
    assert {s["Action"] for s in staging} == {"s3:GetObject", "s3:PutObject"}
    assert all(f"/{remote.STAGING_PREFIX}/*/" in s["Resource"] for s in staging)
    # Nothing staged is left behind, and the log was printed.
    assert not [k for k in s3.objects if k.startswith(remote.STAGING_PREFIX)]
    assert any("FROM scratch" in line for line in lines)


def test_a_failed_build_names_the_phase_and_the_end_of_the_log_and_cleans_up(tmp_path):
    builder, s3, _codebuild, _iam, _logs, _lines = _builder(status="FAILED")

    with pytest.raises(
        remote.RemoteBuildError, match="ended FAILED in phase BUILD(.|\n)*FROM scratch"
    ):
        builder(_spec(tmp_path), tmp_path / "image.tar", False)

    assert not [k for k in s3.objects if k.startswith(remote.STAGING_PREFIX)]


def test_a_build_interrupted_while_running_is_stopped(tmp_path):
    builder, _s3, codebuild, _iam, _logs, _lines = _builder()

    def interrupted(*_args):
        raise KeyboardInterrupt

    builder._sleep = interrupted
    with pytest.raises(KeyboardInterrupt):
        builder(_spec(tmp_path), tmp_path / "image.tar", False)

    assert codebuild.stopped == ["lma-publish-images:1"]


def test_a_download_that_does_not_match_the_build_result_is_refused(tmp_path):
    builder, s3, _codebuild, _iam, _logs, _lines = _builder()
    original = s3.download_file

    def corrupt(bucket, key, path, **kwargs):
        original(bucket, key, path)
        with open(path, "ab") as handle:
            handle.write(b"!")

    s3.download_file = corrupt
    with pytest.raises(remote.RemoteBuildError, match="bytes"):
        builder(_spec(tmp_path), tmp_path / "image.tar", False)


def test_resources_of_the_same_name_without_the_tag_are_left_alone(tmp_path):
    builder, _s3, codebuild, _iam, _logs, _lines = _builder(
        logs=FakeLogs(exists=True, tags={"owner": "someone"})
    )

    with pytest.raises(
        remote.RemoteBuildError, match="was not created by the remote image builder"
    ):
        builder(_spec(tmp_path), tmp_path / "image.tar", False)
    assert not codebuild.started

    role = {
        "Arn": f"arn:aws:iam::{ACCOUNT}:role/lma-publish-images-us-west-2",
        "Tags": [],
    }
    builder, *_ = _builder(iam=FakeIam(role=role))
    with pytest.raises(remote.RemoteBuildError, match="IAM role"):
        builder.ensure()

    builder, *_ = _builder(project={"name": "lma-publish-images", "tags": []})
    with pytest.raises(remote.RemoteBuildError, match="CodeBuild project"):
        builder.ensure()


def test_a_role_made_in_advance_is_used_without_any_iam_call(tmp_path):
    class NoIam:
        def __getattr__(self, name):
            raise AssertionError(f"iam.{name} called")

    arn = f"arn:aws:iam::{ACCOUNT}:role/publisher-image-builder"
    builder, _s3, codebuild, *_ = _builder(
        iam=NoIam(), environ={remote.ROLE_VARIABLE: arn}
    )

    builder(_spec(tmp_path), tmp_path / "image.tar", False)

    assert codebuild.project["serviceRole"] == arn


def test_access_denied_names_the_permissions_a_publish_needs():
    builder, *_ = _builder()

    class DeniedLogs(FakeLogs):
        def create_log_group(self, **kwargs):
            raise _error("AccessDeniedException")

    builder._clients["logs"] = DeniedLogs()
    with pytest.raises(remote.RemoteBuildError, match="codebuild:BatchGetProjects"):
        builder.ensure()


def test_run_script_blocks_the_credentials_endpoints_and_runs_the_local_command(
    tmp_path,
):
    spec = _spec(tmp_path)
    script = remote.run_script(spec, no_cache=True)

    for address in remote.BLOCKED_ADDRESSES:
        assert f"iptables -I DOCKER-USER -d {address} -j REJECT || " in script
    assert "refusing to build" in script
    assert remote.BUILDKIT_IMAGE in script and remote.BUILDX_SHA256_AMD64 in script
    build_line = next(
        line for line in script.splitlines() if line.startswith("docker buildx build")
    )
    for part in (
        "--platform linux/amd64",
        "--provenance=false",
        "--pull",
        "--no-cache",
        "BUILD_SOURCE=publish",
        "--builder lma-remote",
        "--file /tmp/lma-build/Dockerfile",
        "rewrite-timestamp=true",
    ):
        assert part in build_line
    assert build_line.endswith(" /tmp/lma-build/context")


def test_stage_input_holds_the_scripts_dockerfile_and_context_without_skipped_dirs(
    tmp_path,
):
    spec = _spec(tmp_path)
    path = tmp_path / "in.tar.gz"
    digest = remote.stage_input(spec, False, path)

    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    with tarfile.open(path) as archive:
        names = {m.name: m for m in archive.getmembers()}
    assert {
        "run.sh",
        "result.py",
        "Dockerfile",
        "context/Dockerfile",
        "context/src/app.js",
    } <= set(names)
    assert not any("node_modules" in n for n in names)
    assert (
        names["context/run.sh"].mode == 0o755
        and names["context/src/app.js"].mode == 0o644
    )
    # Deterministic: the same input twice is the same bytes.
    assert remote.stage_input(spec, False, tmp_path / "again.tar.gz") == digest


def test_read_result_refuses_malformed_results():
    for raw in (
        b"not json",
        b'{"schemaVersion": 2}',
        b'{"schemaVersion": 1, "tarSha256": "x", "tarBytes": 1}',
        json.dumps({"schemaVersion": 1, "tarSha256": "0" * 64, "tarBytes": 0}).encode(),
    ):
        with pytest.raises(remote.RemoteBuildError):
            remote.read_result(raw, "b:1")


def test_resolve_mode_reads_the_value_then_the_environment():
    assert remote.resolve_mode(None, {}) == "auto"
    assert remote.resolve_mode(None, {remote.MODE_VARIABLE: "Remote"}) == "remote"
    assert remote.resolve_mode("local", {remote.MODE_VARIABLE: "remote"}) == "local"
    with pytest.raises(remote.RemoteBuildError):
        remote.resolve_mode("elsewhere", {})


def test_tar_builder_for_chooses_local_docker_or_codebuild():
    common = {"region": "us-west-2", "bucket": "b", "log": lambda _l: None}
    assert remote.tar_builder_for("auto", local_problem=None, **common) is None
    missing = remote.tar_builder_for(
        "auto",
        local_problem="Docker is not installed.",
        docker_installed=False,
        **common,
    )
    assert isinstance(missing, remote.CodeBuildImageBuilder)
    assert isinstance(
        remote.tar_builder_for("remote", local_problem=None, **common),
        remote.CodeBuildImageBuilder,
    )
    assert remote.tar_builder_for("local", local_problem=None, **common) is None
    # A Docker that is installed but stopped is an error, not a reason to use AWS.
    for mode in ("auto", "local"):
        with pytest.raises(remote.RemoteBuildError, match="LMA_IMAGE_BUILDER=remote"):
            remote.tar_builder_for(
                mode,
                local_problem="Docker is not running.",
                docker_installed=True,
                **common,
            )
    with pytest.raises(remote.RemoteBuildError):
        remote.tar_builder_for(
            "local",
            local_problem="Docker is not installed.",
            docker_installed=False,
            **common,
        )


def test_sigterm_during_a_build_stops_it_and_restores_the_handler(tmp_path):
    import os
    import signal

    builder, s3, codebuild, *_ = _builder()

    def terminate(*_args):
        os.kill(os.getpid(), signal.SIGTERM)

    builder._sleep = terminate
    before = signal.getsignal(signal.SIGTERM)
    # SIGTERM ends the publish (no caller may carry on with the next stack).
    with pytest.raises(SystemExit) as ended:
        builder(_spec(tmp_path), tmp_path / "image.tar", False)
    assert ended.value.code == 128 + signal.SIGTERM

    assert codebuild.stopped == ["lma-publish-images:1"]
    assert not [k for k in s3.objects if k.startswith(remote.STAGING_PREFIX)]
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_publisher_passes_its_mode_region_bucket_and_session(monkeypatch):
    from lma_sdk._core import publish

    seen = {}

    def fake(mode, **kwargs):
        seen.update(kwargs, mode=mode)
        return "builder"

    monkeypatch.setattr(publish.remote_image_builder, "tar_builder_for", fake)
    monkeypatch.setattr(publish, "_check_docker_running", lambda: None)
    monkeypatch.setattr(publish.image_build, "check_buildx", lambda: None)

    class Client:
        session = object()
        region = "eu-west-1"

    publisher = publish.Publisher(Client())
    publisher._region = "eu-west-1"
    publisher._image_builder_mode = "remote"
    assert publisher._image_tar_builder("bucket-eu-west-1") == "builder"
    assert publisher._image_tar_builder("bucket-eu-west-1") == "builder"
    assert seen["mode"] == "remote" and seen["bucket"] == "bucket-eu-west-1"
    assert seen["region"] == "eu-west-1" and seen["session"] is Client.session


def test_the_cli_accepts_the_image_builder_in_any_case():
    from lma_cli.commands import publish as cli

    option = next(p for p in cli.publish_cmd.params if p.name == "image_builder")
    assert option.envvar == "LMA_IMAGE_BUILDER"
    assert option.type.convert("Remote", option, None) == "remote"


def test_build_images_uses_the_tar_builder_and_imports_what_it_wrote(tmp_path):
    from tests.test_images import _oci_tar

    calls = []

    def tar_builder(spec, path, no_cache):
        calls.append((spec.key, no_cache))
        _oci_tar(path, "remote-built")

    spec = images.ImageSpec("vp", _spec(tmp_path).context, "linux/amd64")
    layout = tmp_path / "layout"
    first = images.build_images(
        [spec], layout, tar_builder=tar_builder, log=lambda _l: None
    )
    second = images.build_images(
        [spec], layout, tar_builder=tar_builder, log=lambda _l: None
    )

    assert calls == [("vp", False)]
    assert first == second and images.Store(layout / "oci").complete(
        first["vp"]["digest"]
    )


def test_docker_is_a_prerequisite_only_for_a_local_image_build(monkeypatch):
    from lma_sdk._core import publish

    monkeypatch.setenv("SAM_BUILD_IN_CONTAINER", "false")
    monkeypatch.setattr(
        publish, "_check_docker_running", lambda: "'docker' is not installed."
    )
    monkeypatch.setattr(
        publish.image_build, "check_buildx", lambda: "Docker is not installed."
    )
    for check in ("_check_sam_version", "_check_node_version"):
        monkeypatch.setattr(publish, check, lambda: None)
    monkeypatch.setattr(publish, "_check_command", lambda *_a: None)

    monkeypatch.setattr(publish.shutil, "which", lambda _cmd: None)
    assert publish.check_prerequisites("auto") == []
    assert publish.check_prerequisites("remote") == []
    assert "'docker' is not installed." in publish.check_prerequisites("local")
    # Installed but stopped: auto reports it (once) rather than going to AWS.
    monkeypatch.setenv("SAM_BUILD_IN_CONTAINER", "true")
    monkeypatch.setattr(publish.shutil, "which", lambda _cmd: "/usr/bin/docker")
    monkeypatch.setattr(
        publish, "_check_docker_running", lambda: "Docker is not running."
    )
    errors = publish.check_prerequisites("auto")
    assert sum(e.startswith("Docker is not running.") for e in errors) == 1


def test_a_permissions_boundary_is_set_on_the_role_it_creates(tmp_path):
    boundary = f"arn:aws:iam::{ACCOUNT}:policy/required-boundary"
    created = {}

    class BoundaryIam(FakeIam):
        def create_role(self, RoleName, **kwargs):
            created.update(kwargs)
            return super().create_role(RoleName, **kwargs)

    builder, *_ = _builder(
        iam=BoundaryIam(), environ={remote.BOUNDARY_VARIABLE: boundary}
    )
    builder.ensure()
    assert created["PermissionsBoundary"] == boundary
    with pytest.raises(remote.RemoteBuildError):
        _builder(environ={remote.BOUNDARY_VARIABLE: "not-an-arn"})


def test_a_missing_docker_for_sam_says_why_it_is_still_needed(monkeypatch):
    from lma_sdk._core import publish

    monkeypatch.setenv("SAM_BUILD_IN_CONTAINER", "true")
    monkeypatch.setattr(
        publish, "_check_docker_running", lambda: "'docker' is not installed."
    )
    for check in ("_check_sam_version", "_check_node_version"):
        monkeypatch.setattr(publish, check, lambda: None)
    monkeypatch.setattr(publish, "_check_command", lambda *_a: None)
    (error,) = publish.check_prerequisites("remote")
    assert "SAM_BUILD_IN_CONTAINER=false" in error
