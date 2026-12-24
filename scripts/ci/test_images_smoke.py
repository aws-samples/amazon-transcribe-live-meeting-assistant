# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""scripts/ci/images_smoke.py builds what the publish builds, and reports every failure."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from lma_sdk._core import images as image_build
from lma_sdk._core import lambda_build, publish

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "ci"))

import images_smoke  # noqa: E402


def test_covers_every_stack_whose_publish_builds_an_image():
    names = {s.name for s in images_smoke.image_stacks()}
    expected = set(publish.CONTAINER_IMAGES) | {
        s.name
        for s in publish.STACK_DEFINITIONS
        if s.package_type
        in (publish.StackPackageType.AI_STACK, publish.StackPackageType.LAMBDA_ZIPS)
    }
    assert names == expected
    assert {
        "lma-websocket-transcriber-stack",
        "lma-virtual-participant-stack",
        "lma-ai-stack",
        "lma-meetingassist-setup-stack",
    } <= names


class _Captured(Exception):
    pass


def _publisher_specs(monkeypatch, stack_name: str) -> list:
    """The specs ``Publisher._publish_container_images`` hands to ``build_images``."""
    seen: list = []

    def capture(specs, *_a, **_kw):
        seen.extend(specs)
        raise _Captured

    monkeypatch.setattr(image_build, "build_images", capture)
    monkeypatch.setattr(publish.Publisher, "_image_tar_builder", lambda self, bucket: None)
    stack_def = next(s for s in publish.STACK_DEFINITIONS if s.name == stack_name)
    with pytest.raises(_Captured):
        publish.Publisher(client=None)._publish_container_images(  # noqa: SLF001
            stack_def=stack_def,
            project_dir=REPO_ROOT,
            bucket="b",
            prefix_and_version="p/9",
            force=False,
        )
    return seen


def _fields(spec) -> tuple:
    return (spec.key, spec.context, spec.platform, spec.build_args, spec.stacks, spec.soci)


@pytest.mark.parametrize("stack_name", sorted(publish.CONTAINER_IMAGES))
def test_container_specs_are_the_ones_the_publish_builds(monkeypatch, stack_name):
    """Compared with what the publisher itself builds, so a change there fails here."""
    smoke = [_fields(s) for s in images_smoke.container_specs(REPO_ROOT, stack_name)]
    assert smoke == [_fields(s) for s in _publisher_specs(monkeypatch, stack_name)]
    assert smoke, stack_name


def test_the_vp_image_carries_its_build_info_and_a_soci_index():
    (vp,) = images_smoke.container_specs(REPO_ROOT, "lma-virtual-participant-stack")
    assert vp.soci is True
    assert vp.build_args["BUILD_SOURCE"] == "publish"


def test_finds_the_lambda_packages_the_publish_builds():
    stacks = {s.name: s for s in images_smoke.image_stacks()}
    ai = images_smoke.lambda_packages(REPO_ROOT, stacks["lma-ai-stack"])
    assert any(p.kind == "image" for p in ai)
    setup = images_smoke.lambda_packages(REPO_ROOT, stacks["lma-meetingassist-setup-stack"])
    assert setup, "the setup stack's zips and layers"


@pytest.fixture()
def docker_ok(monkeypatch):
    monkeypatch.setattr(publish, "_check_docker_running", lambda: None)
    monkeypatch.setattr(image_build, "check_buildx", lambda: None)


def test_builds_every_stack_after_a_failure_and_exits_1(monkeypatch, capsys, docker_ok):
    seen = []

    def fake_build(project_dir, stack, *, no_cache, workers, log):
        seen.append((stack.name, no_cache, workers))
        if stack.name == "lma-ai-stack":
            raise lambda_build.LambdaBuildError("boom")
        return 1

    monkeypatch.setattr(images_smoke, "build_stack", fake_build)
    assert images_smoke.main(["--project-dir", str(REPO_ROOT), "--workers", "6"]) == 1
    assert [name for name, _, _ in seen] == [s.name for s in images_smoke.image_stacks()]
    assert all(no_cache is True and workers == 6 for _, no_cache, workers in seen)
    out = capsys.readouterr().out
    assert "lma-ai-stack: FAILED: boom" in out


def test_exits_0_when_every_build_succeeds_and_honours_stack_and_cache(monkeypatch, docker_ok):
    seen = []
    monkeypatch.setattr(
        images_smoke,
        "build_stack",
        lambda project_dir, stack, *, no_cache, workers, log: (
            seen.append((stack.name, no_cache)) or 2
        ),
    )
    argv = ["--project-dir", str(REPO_ROOT), "--stack", "lma-ai-stack", "--use-cache"]
    assert images_smoke.main(argv) == 0
    assert seen == [("lma-ai-stack", False)]


def test_refuses_without_docker(monkeypatch, capsys):
    monkeypatch.setattr(publish, "_check_docker_running", lambda: "Docker is not running.")
    assert images_smoke.main(["--project-dir", str(REPO_ROOT)]) == 1
    assert "Docker is not running" in capsys.readouterr().err


def test_rejects_a_stack_without_images(docker_ok):
    assert images_smoke.main(["--project-dir", str(REPO_ROOT), "--stack", "lma-vpc-stack"]) == 2


@pytest.mark.parametrize(
    "message",
    [
        "unexpected status from GET request to https://public.ecr.aws/v2/x/manifests/y: 429 ",
        "toomanyrequests: You have reached your pull rate limit",
        "429 Too Many Requests",
    ],
)
def test_recognises_a_registry_rate_limit(message):
    assert images_smoke.rate_limited(message)


@pytest.mark.parametrize("message", ["COPY failed: file not found", "exit code 1429x"])
def test_other_failures_are_not_rate_limits(message):
    assert not images_smoke.rate_limited(message)


def test_a_rate_limited_stack_is_built_once_more(monkeypatch, docker_ok):
    calls, pauses = [], []

    def fake_build(project_dir, stack, *, no_cache, workers, log):
        calls.append(stack.name)
        if calls.count(stack.name) == 1:
            raise image_build.ImageBuildError("GET https://public.ecr.aws/...: 429 ")
        return 1

    monkeypatch.setattr(images_smoke, "build_stack", fake_build)
    monkeypatch.setattr(images_smoke, "sleep", pauses.append)
    argv = ["--project-dir", str(REPO_ROOT), "--stack", "lma-websocket-transcriber-stack"]
    assert images_smoke.main(argv) == 0
    assert calls == ["lma-websocket-transcriber-stack"] * 2
    assert pauses == [images_smoke.RATE_LIMIT_PAUSE_SECONDS]


def test_a_stack_is_retried_only_once_and_only_for_a_rate_limit(monkeypatch, docker_ok):
    calls = []

    def always(message):
        def fake_build(project_dir, stack, *, no_cache, workers, log):
            calls.append(stack.name)
            raise image_build.ImageBuildError(message)

        return fake_build

    monkeypatch.setattr(images_smoke, "sleep", lambda _s: None)
    argv = ["--project-dir", str(REPO_ROOT), "--stack", "lma-websocket-transcriber-stack"]
    monkeypatch.setattr(images_smoke, "build_stack", always("429 Too Many Requests"))
    assert images_smoke.main(argv) == 1
    assert len(calls) == 2
    calls.clear()
    monkeypatch.setattr(images_smoke, "build_stack", always("COPY failed"))
    assert images_smoke.main(argv) == 1
    assert len(calls) == 1
