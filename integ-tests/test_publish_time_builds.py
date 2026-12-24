# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What a deployed stack serves and runs, now that the publish builds it.

The publish builds the web UI, the browser extension, the desktop app's source
zips and the transcriber and Virtual Participant images; the stack adds only its
own configuration at deployment and copies the images. Only a deployed stack
shows that those deploy-time steps ran and produced what the clients read:

``test_web_ui_serves_its_runtime_config``
    ``/runtime-config.json`` is JSON (not the ``index.html`` CloudFront returns
    for a missing object) and names this stack's GraphQL endpoint, Region and
    user pool.
``test_browser_extension_download_carries_the_stack_config``
    The extension zip the stack serves holds a ``lma_config.json`` that is valid
    JSON and names this stack's endpoints, and its recording messages are the
    stack's parameter values (``json.dumps`` keeps a quote in one valid).
``test_desktop_app_downloads_carry_the_stack_config``
    Each desktop app zip holds a ``lma-config.json`` naming this stack.
``test_transcriber_runs_the_published_image_by_digest``
    The transcriber's task definition names its image by ``@sha256:`` digest, and
    that image is in the stack's own repository.
``test_stack_builds_nothing_while_deploying``
    No nested stack has a CodeBuild project except the AI stack's MCP layer
    builder, which runs when an admin installs an MCP server.

Read-only, seconds:

    AWS_PROFILE=default python -m pytest integ-tests/test_publish_time_builds.py --stack-name <stack>
"""

from __future__ import annotations

import io
import json
import urllib.request
import zipfile

import pytest

TIMEOUT = 60


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as response:  # nosec B310 - https stack endpoint
        return response.read()


@pytest.fixture(scope="module")
def cloudformation(client):
    return client.session.client("cloudformation", region_name=client.region)


@pytest.fixture(scope="module")
def nested(client, cloudformation) -> dict[str, str]:
    """Logical id -> physical id of the root stack's nested stacks."""
    found: dict[str, str] = {}
    paginator = cloudformation.get_paginator("list_stack_resources")
    for page in paginator.paginate(StackName=client.stack_name):
        for resource in page["StackResourceSummaries"]:
            if resource["ResourceType"] == "AWS::CloudFormation::Stack" and resource.get(
                "PhysicalResourceId"
            ):
                found[resource["LogicalResourceId"]] = resource["PhysicalResourceId"]
    return found


@pytest.fixture(scope="module")
def parameters(client, cloudformation) -> dict[str, str]:
    stack = cloudformation.describe_stacks(StackName=client.stack_name)["Stacks"][0]
    return {p["ParameterKey"]: p.get("ParameterValue", "") for p in stack.get("Parameters", [])}


def _web_url(outputs) -> str:
    url = (outputs.get("ApplicationCloudfrontEndpoint") or outputs.get("CloudfrontEndpoint") or "").rstrip("/")
    assert url, "stack has no ApplicationCloudfrontEndpoint output"
    return url


def _zip_json(url: str, name: str) -> dict:
    archive = zipfile.ZipFile(io.BytesIO(_get(url)))
    assert name in archive.namelist(), f"{url} holds no {name}"
    return json.loads(archive.read(name))


def test_web_ui_serves_its_runtime_config(client, outputs) -> None:
    body = _get(_web_url(outputs) + "/runtime-config.json")
    try:
        config = json.loads(body)
    except ValueError:
        pytest.fail(f"/runtime-config.json is not JSON (got {body[:120]!r})")
    assert isinstance(config, dict)
    assert config.get("VITE_AWS_REGION") == client.region
    graphql = outputs.get("AppSyncGraphQLUrl") or outputs.get("GraphQLUrl")
    if graphql:
        assert config.get("VITE_APPSYNC_GRAPHQL_URL") == graphql
    assert config.get("VITE_USER_POOL_ID", "").startswith(f"{client.region}_")
    assert all(isinstance(v, str) for v in config.values())
    # The REST and realtime APIs the web UI calls, and how it receives live updates.
    if outputs.get("ApiBaseUrl"):
        assert config.get("VITE_LMA_API_URL", "").rstrip("/") == outputs["ApiBaseUrl"].rstrip("/")
        assert config.get("VITE_LMA_REALTIME_URL") == outputs.get("RealtimeUrl")
        assert config.get("VITE_LMA_REALTIME_MODE") in ("websocket", "poll"), config.get("VITE_LMA_REALTIME_MODE")


def test_browser_extension_download_carries_the_stack_config(outputs, parameters) -> None:
    url = outputs.get("ChromeExtensionDownloadUrl")
    assert url, "stack has no ChromeExtensionDownloadUrl output"
    config = _zip_json(url, "lma_config.json")
    assert config["cloudfrontEndpoint"].rstrip("/") == _web_url(outputs)
    assert config["wssEndpoint"].startswith("wss://")
    assert config["clientId"]
    if outputs.get("ApiBaseUrl"):
        # "Continue an existing meeting" calls the REST API.
        assert config.get("apiEndpoint", "").rstrip("/") == outputs["ApiBaseUrl"].rstrip("/")
    for key, parameter in (
        ("recordingMessage", "StartRecordingMessage"),
        ("stopRecordingMessage", "StopRecordingMessage"),
        ("recordingDisclaimer", "RecordingDisclaimer"),
    ):
        if parameter in parameters:
            assert config[key] == parameters[parameter], key


def test_desktop_app_downloads_carry_the_stack_config(client, outputs) -> None:
    mac_url = outputs.get("DesktopCaptureAppDownloadUrl")
    assert mac_url, "stack has no DesktopCaptureAppDownloadUrl output"
    urls = [mac_url, mac_url.replace("-macos-v", "-windows-v")]
    for url in urls:
        config = _zip_json(url, "lma-config.json")
        assert config["stackName"] == client.stack_name, url
        assert config["webEndpoint"].rstrip("/") == _web_url(outputs), url
        assert config["userPoolId"].startswith(f"{client.region}_"), url
        if outputs.get("ApiBaseUrl"):
            assert config.get("apiEndpoint", "").rstrip("/") == outputs["ApiBaseUrl"].rstrip("/"), url


def test_transcriber_runs_the_published_image_by_digest(client, cloudformation, nested) -> None:
    transcriber = nested.get("WEBSOCKETTRANSCRIBERSTACK")
    assert transcriber, "stack has no WEBSOCKETTRANSCRIBERSTACK"
    task_definition = cloudformation.describe_stack_resource(
        StackName=transcriber, LogicalResourceId="TranscriberWebsocketTaskDef"
    )["StackResourceDetail"]["PhysicalResourceId"]
    ecs = client.session.client("ecs", region_name=client.region)
    (container,) = ecs.describe_task_definition(taskDefinition=task_definition)["taskDefinition"][
        "containerDefinitions"
    ]
    repository_uri, _, digest = container["image"].partition("@")
    assert digest.startswith("sha256:"), f"the task definition names {container['image']}, not a digest"
    ecr = client.session.client("ecr", region_name=client.region)
    images = ecr.describe_images(
        repositoryName=repository_uri.split("/", 1)[1], imageIds=[{"imageDigest": digest}]
    )["imageDetails"]
    assert images and images[0]["imageDigest"] == digest


def test_stack_builds_nothing_while_deploying(client, cloudformation, nested) -> None:
    projects = []
    for logical, physical in nested.items():
        paginator = cloudformation.get_paginator("list_stack_resources")
        for page in paginator.paginate(StackName=physical):
            projects += [
                f"{logical}/{r['LogicalResourceId']}"
                for r in page["StackResourceSummaries"]
                if r["ResourceType"] == "AWS::CodeBuild::Project"
            ]
    assert sorted(projects) == ["AISTACK/MCPLayerBuildProject"]
