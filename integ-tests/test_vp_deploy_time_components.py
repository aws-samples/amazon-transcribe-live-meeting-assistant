# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Virtual Participant runs the image its stack completed at deployment.

On the ``EC2`` and ``FARGATE`` launch types the stack's ``ImageBootstrap`` adds the
components the published image leaves out (ffmpeg's Debian packages, the CloakBrowser
Chromium build, the Zoom Meeting SDK and the Azure Communication Services calling SDK
and effects package; ``lma-virtual-participant-stack/deploy-time-components.json``) and answers the
completed image's digest. Only a deployed stack shows that the bootstrap reached the
publishers, built the layer and put the image, and that the task definition runs it.

Read-only, seconds:

``test_the_task_definition_runs_the_completed_image``
    The task definition's image is in the stack's repository, tagged
    ``lma-components-<key>``; it is an image index whose image manifest has exactly
    one layer more than the published image's, and whose SOCI index annotation
    names that manifest.

``test_the_completed_image_holds_ffmpegs_debian_packages``
    The added layer opens with ``/opt/lma-ffmpeg``: ``usr/bin/ffmpeg`` and its
    libraries, owned by root, and ``DEBIAN-PACKAGES.txt`` naming exactly the
    packages, versions and SHA-256s the stack's template pins for the image's
    architecture, with a dpkg status record for each in ``/var/lib/dpkg/status.d``.
    Streams that part of the layer from ECR (about 65 MB) and stops.

``test_the_completed_image_holds_each_listed_licence_file``
    Each file a component lists (the CloakBrowser Binary License) is in that
    component's directory in the added layer, with the SHA-256 the template pins.
    Streams the layer up to the last such file (about 280 MB) and stops.

The stack must use ``VPLaunchType`` ``EC2`` or ``FARGATE``; on ``MICROVM`` (the
default) the test skips, as Lambda builds that image in the account with the
components installed.

    AWS_PROFILE=default python -m pytest integ-tests/test_vp_deploy_time_components.py --stack-name <stack>
"""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
import urllib.request

import boto3
import pytest

pytestmark = pytest.mark.optional_feature

TAG_PREFIX = "lma-components-"
SOCI_INDEX = "com.amazon.soci.index-digest"
SOCI_IMAGE = "com.amazon.soci.image-manifest-digest"


def _nested_stack(cfn, stack: str, logical_id: str) -> str:
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        for resource in page["StackResourceSummaries"]:
            if resource["LogicalResourceId"] == logical_id:
                return resource["PhysicalResourceId"]
    pytest.skip(f"{logical_id} is not deployed in {stack}")


def _manifest(ecr, repository: str, digest: str) -> dict:
    images = ecr.batch_get_image(
        repositoryName=repository,
        imageIds=[{"imageDigest": digest}],
        acceptedMediaTypes=[
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
        ],
    )["images"]
    assert images, f"{digest} is not in {repository}"
    return json.loads(images[0]["imageManifest"])


def _ecs_vp_stack(cfn, stack_name: str) -> str:
    vp_stack = _nested_stack(cfn, stack_name, "VIRTUALPARTICIPANTSTACK")
    parameters = {
        p["ParameterKey"]: p.get("ParameterValue") or ""
        for p in cfn.describe_stacks(StackName=vp_stack)["Stacks"][0].get("Parameters", [])
    }
    if parameters.get("VPLaunchType") not in ("EC2", "FARGATE"):
        pytest.skip(
            f"VPLaunchType is {parameters.get('VPLaunchType') or 'unknown'}; this test needs EC2 or FARGATE"
        )
    return vp_stack


def _task_image(cfn, ecs, vp_stack: str) -> tuple[str, str]:
    """``(repository, digest)`` of the image the task definition runs."""
    resources = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for page in cfn.get_paginator("list_stack_resources").paginate(StackName=vp_stack)
        for r in page["StackResourceSummaries"]
    }
    repository = resources["ImageRepo"]
    image = ecs.describe_task_definition(taskDefinition=resources["TaskDefinition"])[
        "taskDefinition"
    ]["containerDefinitions"][0]["image"]
    uri, _, digest = image.partition("@")
    assert uri.endswith("/" + repository) and digest.startswith("sha256:"), image
    return repository, digest


def test_the_task_definition_runs_the_completed_image(stack_name: str, region: str | None) -> None:
    session = boto3.Session(region_name=region)
    cfn, ecs, ecr = session.client("cloudformation"), session.client("ecs"), session.client("ecr")
    vp_stack = _ecs_vp_stack(cfn, stack_name)
    repository, digest = _task_image(cfn, ecs, vp_stack)

    tags = ecr.describe_images(repositoryName=repository, imageIds=[{"imageDigest": digest}])[
        "imageDetails"
    ][0].get("imageTags", [])
    assert any(t.startswith(TAG_PREFIX) for t in tags), f"{digest} has no {TAG_PREFIX} tag: {tags}"

    # The published image is the one the template names before the components.
    template = cfn.get_template(StackName=vp_stack, TemplateStage="Processed")["TemplateBody"]
    text = template if isinstance(template, str) else json.dumps(template)
    found = re.search(r'"?PublishedImageDigest"?\s*:\s*"?sha256:([0-9a-f]{64})', text)
    assert found, f"{vp_stack}'s template names no PublishedImageDigest"
    published = found.group(1)
    completed_index = _manifest(ecr, repository, digest)
    published_index = _manifest(ecr, repository, "sha256:" + published)

    def image_of(index: dict) -> dict:
        (entry,) = [m for m in index["manifests"] if SOCI_IMAGE not in (m.get("annotations") or {})]
        return entry

    completed, original = image_of(completed_index), image_of(published_index)
    completed_layers = _manifest(ecr, repository, completed["digest"])["layers"]
    original_layers = _manifest(ecr, repository, original["digest"])["layers"]
    assert completed_layers[:-1] == original_layers
    assert len(completed_layers) == len(original_layers) + 1
    soci = [m for m in completed_index["manifests"] if SOCI_IMAGE in (m.get("annotations") or {})]
    if soci:
        assert soci[0]["annotations"][SOCI_IMAGE] == completed["digest"]
        assert completed["annotations"][SOCI_INDEX] == soci[0]["digest"]


def _pinned_debian(cfn, vp_stack: str) -> dict:
    """The Debian component of the spec stamped into the VP template."""
    template = cfn.get_template(StackName=vp_stack, TemplateStage="Processed")["TemplateBody"]
    body = template if isinstance(template, dict) else json.loads(template)
    spec = json.loads(body["Resources"]["ImageBootstrap"]["Properties"]["Components"])
    found = [c for c in spec["components"] if c.get("kind") == "debian"]
    if not found:
        pytest.skip(f"{vp_stack}'s release adds no Debian packages at deployment")
    return found[0]


def test_the_completed_image_holds_ffmpegs_debian_packages(stack_name: str, region: str | None) -> None:
    session = boto3.Session(region_name=region)
    cfn, ecs, ecr = session.client("cloudformation"), session.client("ecs"), session.client("ecr")
    vp_stack = _ecs_vp_stack(cfn, stack_name)
    repository, digest = _task_image(cfn, ecs, vp_stack)
    component = _pinned_debian(cfn, vp_stack)
    index = _manifest(ecr, repository, digest)
    (entry,) = [m for m in index["manifests"] if SOCI_IMAGE not in (m.get("annotations") or {})]
    manifest = _manifest(ecr, repository, entry["digest"])
    config = manifest["config"]["digest"]
    arch = json.loads(
        urllib.request.urlopen(  # nosec B310 - an ECR presigned https URL
            ecr.get_download_url_for_layer(repositoryName=repository, layerDigest=config)["downloadUrl"],
            timeout=60,
        ).read()
    )["architecture"]
    pinned = component["architectures"][arch]["packages"]
    root = component["path"]
    url = ecr.get_download_url_for_layer(
        repositoryName=repository, layerDigest=manifest["layers"][-1]["digest"]
    )["downloadUrl"]

    found: dict = {}
    records: set = set()
    listing = ""
    with urllib.request.urlopen(url, timeout=120) as response, tarfile.open(  # nosec B310 - ECR presigned https URL
        fileobj=response, mode="r|gz"
    ) as layer:
        for member in layer:
            if member.name == f"{root}/DEBIAN-PACKAGES.txt":
                listing = layer.extractfile(member).read().decode()
                break
            if member.name.startswith(root + "/"):
                found[member.name[len(root) + 1 :]] = member
            elif member.name.startswith("var/lib/dpkg/status.d/") and member.isreg():
                records.add(member.name.rsplit("/", 1)[1])
    assert listing, f"the added layer has no {root}/DEBIAN-PACKAGES.txt"

    ffmpeg = found["usr/bin/ffmpeg"]
    assert ffmpeg.isreg() and ffmpeg.mode == 0o755 and (ffmpeg.uid, ffmpeg.gid) == (0, 0)
    triplet = {"amd64": "x86_64-linux-gnu", "arm64": "aarch64-linux-gnu"}[arch]
    for library in ("libavcodec.so.61", "libx264.so.164", "libx265.so.215"):
        assert f"usr/lib/{triplet}/{library}" in found, library
    assert "usr/share/doc/ffmpeg/copyright" in found
    rows = [line.split() for line in listing.splitlines() if line and not line.startswith("#")]
    assert [(r[0], r[1], r[3]) for r in rows] == [(p["package"], p["version"], p["sha256"]) for p in pinned]
    assert all(r[4].startswith("https://snapshot.debian.org/archive/") for r in rows)
    if component.get("statusDirectory"):
        assert records == {p["package"] for p in pinned}


def _spec(cfn, vp_stack: str) -> dict:
    template = cfn.get_template(StackName=vp_stack, TemplateStage="Processed")["TemplateBody"]
    body = template if isinstance(template, dict) else json.loads(template)
    return json.loads(body["Resources"]["ImageBootstrap"]["Properties"]["Components"])


def test_the_completed_image_holds_each_listed_licence_file(stack_name: str, region: str | None) -> None:
    session = boto3.Session(region_name=region)
    cfn, ecs, ecr = session.client("cloudformation"), session.client("ecs"), session.client("ecr")
    vp_stack = _ecs_vp_stack(cfn, stack_name)
    repository, digest = _task_image(cfn, ecs, vp_stack)
    index = _manifest(ecr, repository, digest)
    (entry,) = [m for m in index["manifests"] if SOCI_IMAGE not in (m.get("annotations") or {})]
    manifest = _manifest(ecr, repository, entry["digest"])
    config = manifest["config"]["digest"]
    arch = json.loads(
        urllib.request.urlopen(  # nosec B310 - an ECR presigned https URL
            ecr.get_download_url_for_layer(repositoryName=repository, layerDigest=config)["downloadUrl"],
            timeout=60,
        ).read()
    )["architecture"]
    wanted = {}
    for component in _spec(cfn, vp_stack)["components"]:
        fields = {**component, **(component.get("architectures") or {}).get(arch, {})}
        for item in component.get("files") or []:
            wanted[f"{fields['path']}/{item['name']}"] = item["sha256"]
    if not wanted:
        pytest.skip(f"{vp_stack}'s release lists no licence file for a component")
    url = ecr.get_download_url_for_layer(
        repositoryName=repository, layerDigest=manifest["layers"][-1]["digest"]
    )["downloadUrl"]

    found = {}
    with urllib.request.urlopen(url, timeout=300) as response, tarfile.open(  # nosec B310 - ECR presigned https URL
        fileobj=response, mode="r|gz"
    ) as layer:
        for member in layer:
            if member.name in wanted and member.isreg():
                found[member.name] = (hashlib.sha256(layer.extractfile(member).read()).hexdigest(), member.mode)
                if len(found) == len(wanted):
                    break
    assert {name: value[0] for name, value in found.items()} == wanted
    assert all(mode == 0o644 for _, mode in found.values())
