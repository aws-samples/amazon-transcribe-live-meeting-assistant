#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Build every image `lma publish` builds, with the local Docker, and upload nothing.

The publish-time image build with the real tools: the transcriber and Virtual
Participant images, the AI stack's Lambda images and zips, and the meeting
assistant setup stack's zips and layers, each one `docker buildx build` exactly as
`lma publish` runs it (the same specs, Dockerfiles, build contexts and builders,
from ``lma_sdk._core.publish``), into a layout of its own so the publish's cache in
``.lma-publish/images/`` is left alone. No AWS: nothing is uploaded and no
credentials are read. Every image is built with ``--no-cache`` unless
``--use-cache`` is given, because a smoke test that reuses a cached image has
checked nothing.

Run it as ``make images-smoke``. Docker with the buildx plugin must be running.
The GitHub workflow's *Publish-time image builds* job runs it on pull requests
that change an image's sources; on a host without Docker,
``make remote TARGET=images-smoke`` runs it on the remote runner's gate project
(docs/remote-runner.md).

It builds every stack even after one fails, then exits 1 naming each failure, so
one run reports every broken build.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path
from typing import Callable

from lma_sdk._core import images as image_build
from lma_sdk._core import lambda_build, publish

#: Under the checkout's gitignored .lma-publish/, beside the publish's own cache.
SMOKE_LAYOUT_DIR = Path(".lma-publish", "images-smoke")
SMOKE_LAMBDA_DIR = Path(".lma-publish", "lambda-smoke")

#: The package types whose publish builds Lambda functions with lambda_build.
LAMBDA_BUILD_TYPES = {
    publish.StackPackageType.AI_STACK,
    publish.StackPackageType.LAMBDA_ZIPS,
}


#: A registry's answer to too many anonymous requests (public.ecr.aws and Docker
#: Hub both send 429), which says nothing about the build. A stack that fails with
#: it is built once more after this pause; any other failure is reported at once.
RATE_LIMIT_PAUSE_SECONDS = 90
_RATE_LIMITED = re.compile(r"\b429\b|too many requests|toomanyrequests", re.IGNORECASE)


def rate_limited(message: str) -> bool:
    """Whether a build failed because a registry refused it for too many requests."""
    return bool(_RATE_LIMITED.search(message))


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def image_stacks() -> list[publish.StackDefinition]:
    """Every stack whose publish builds an image, in publish order."""
    return [
        s
        for s in publish.STACK_DEFINITIONS
        if s.name in publish.CONTAINER_IMAGES or s.package_type in LAMBDA_BUILD_TYPES
    ]


def container_specs(project_dir: Path, stack_name: str) -> list[image_build.ImageSpec]:
    """The image specs the publish builds for ``stack_name`` (``_publish_container_images``)."""
    stack_dir = project_dir / stack_name
    specs = []
    for key, context, platform in publish.CONTAINER_IMAGES.get(stack_name, ()):
        context_dir = stack_dir / context
        build_args = {}
        if stack_name == "lma-virtual-participant-stack":
            build_args = {
                "BUILD_SOURCE": "publish",
                "GIT_COMMIT": publish._calculate_dir_hash(context_dir),  # noqa: SLF001
            }
        if key in publish.DEPLOY_TIME_COMPONENTS:
            build_args.update(publish.DEPLOY_TIME_COMPONENTS[key][1])
        specs.append(
            image_build.ImageSpec(
                key=key,
                context=context_dir,
                platform=platform,
                build_args=build_args,
                stacks=(stack_name,),
                soci=key in publish.SOCI_IMAGES,
            )
        )
    return specs


def lambda_packages(project_dir: Path, stack: publish.StackDefinition) -> list:
    """The functions and layers the publish builds for ``stack``."""
    stack_dir = project_dir / stack.name
    if stack.package_type == publish.StackPackageType.AI_STACK:
        return lambda_build.discover(stack_dir / (stack.deployment_subdir or "deployment"))
    found = lambda_build.discover_template_zips(stack_dir / stack.template_file, stack.name)
    return list({id(p): p for p in found.values()}.values())


def build_stack(
    project_dir: Path,
    stack: publish.StackDefinition,
    *,
    no_cache: bool,
    workers: int,
    log: Callable[[str], None],
) -> int:
    """Build ``stack``'s images and zips; the number built."""
    layout_dir = project_dir / SMOKE_LAYOUT_DIR
    count = 0
    specs = container_specs(project_dir, stack.name)
    if specs:
        records = image_build.build_images(specs, layout_dir, no_cache=no_cache, log=log)
        # The publish's check that the image holds none of the components the
        # stack's ImageBootstrap adds at deployment.
        for key, record in records.items():
            if key in publish.DEPLOY_TIME_COMPONENTS:
                publish.check_published_without_components(
                    layout_dir,
                    record["digest"],
                    project_dir / stack.name / publish.DEPLOY_TIME_COMPONENTS[key][0],
                    key,
                )
        count += len(records)
    if stack.package_type in LAMBDA_BUILD_TYPES:
        packages = lambda_packages(project_dir, stack)
        builder = lambda_build.Builder(
            project_dir / stack.name,
            project_dir / SMOKE_LAMBDA_DIR,
            no_cache=no_cache,
            log=log,
            workers=workers,
            stack_name=stack.name,
        )
        built = builder.build(packages, layout_dir)
        count += len(built.images) + len(built.zips)
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--project-dir", type=Path, default=Path.cwd())
    parser.add_argument(
        "--use-cache", action="store_true", help="reuse cached images and build steps"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=lambda_build.BUILD_WORKERS,
        help="Lambda builds run at once (default: the publish's local value)",
    )
    parser.add_argument(
        "--stack", action="append", default=[], help="build only this stack (repeatable)"
    )
    args = parser.parse_args(argv)
    project_dir = args.project_dir.resolve()

    problem = publish._check_docker_running() or image_build.check_buildx()  # noqa: SLF001
    if problem:
        print(f"images-smoke: {problem}", file=sys.stderr)
        return 1

    stacks = image_stacks()
    unknown = set(args.stack) - {s.name for s in stacks}
    if unknown:
        print(f"images-smoke: no images in {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    if args.stack:
        stacks = [s for s in stacks if s.name in args.stack]

    def log(line: str) -> None:
        print(line, flush=True)

    results: list[tuple[str, str, float]] = []
    for stack in stacks:
        print(f"##### images-smoke: {stack.name}", flush=True)
        started = time.monotonic()
        for attempt in (1, 2):
            try:
                count = build_stack(
                    project_dir, stack, no_cache=not args.use_cache, workers=args.workers, log=log
                )
                outcome = f"{count} built"
                break
            except (image_build.ImageBuildError, lambda_build.LambdaBuildError) as error:
                outcome = f"FAILED: {error}"
                if attempt == 1 and rate_limited(str(error)):
                    print(
                        f"##### images-smoke: {stack.name}: a registry refused a request for too "
                        f"many requests; building it once more in {RATE_LIMIT_PAUSE_SECONDS} s",
                        flush=True,
                    )
                    sleep(RATE_LIMIT_PAUSE_SECONDS)
                    continue
                break
        results.append((stack.name, outcome, time.monotonic() - started))

    print("##### images-smoke: summary", flush=True)
    for name, outcome, seconds in results:
        print(f"{name}: {outcome} ({seconds / 60:.1f} min)", flush=True)
    return 1 if any(outcome.startswith("FAILED") for _, outcome, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())
