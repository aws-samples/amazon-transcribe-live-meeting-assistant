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


def test_container_specs_match_the_publish():
    specs = images_smoke.container_specs(REPO_ROOT, "lma-virtual-participant-stack")
    assert [s.key for s in specs] == ["virtual-participant"]
    (vp,) = specs
    assert vp.context == REPO_ROOT / "lma-virtual-participant-stack" / "backend"
    assert vp.platform == "linux/amd64"
    assert vp.soci is True
    assert vp.build_args["BUILD_SOURCE"] == "publish"
    assert vp.build_args["GIT_COMMIT"] == publish._calculate_dir_hash(vp.context)  # noqa: SLF001
    (transcriber,) = images_smoke.container_specs(REPO_ROOT, "lma-websocket-transcriber-stack")
    assert transcriber.build_args == {}
    assert transcriber.soci is False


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
