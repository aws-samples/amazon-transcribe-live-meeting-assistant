# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the custom resource that deploys the prebuilt web UI.

No AWS calls: S3, CloudFront and CloudFormation are replaced with recording fakes,
and the UI bundle is a zip built in the test.
"""

from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import index  # noqa: E402  pylint: disable=wrong-import-position

CONFIG = {
    "VITE_USER_POOL_ID": "us-east-1_abc",
    "VITE_AWS_REGION": "us-east-1",
    "VITE_ALLOWED_EMBED_ORIGINS": 'https://a.example.com,"quoted"',
}


def bundle(files: Dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return buffer.getvalue()


class FakeS3:
    def __init__(self, source: bytes):
        self.source = source
        self.puts: List[Dict[str, Any]] = []
        self.fail_download = False

    def download_file(self, bucket: str, key: str, path: str) -> None:
        if self.fail_download:
            raise RuntimeError(f"NoSuchKey {bucket}/{key}")
        Path(path).write_bytes(self.source)

    def put_object(self, **kwargs: Any) -> None:
        self.puts.append(kwargs)


class FakeCloudFront:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def create_invalidation(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        return {"Invalidation": {"Id": "I123"}}


class FakeCloudFormation:
    def __init__(self, status: str) -> None:
        self.status = status

    def describe_stacks(self, StackName: str) -> Dict[str, Any]:  # noqa: N803
        return {"Stacks": [{"StackStatus": self.status}]}


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch):
    s3 = FakeS3(
        bundle(
            {
                "index.html": b"<html></html>",
                "assets/index-abc.js": b"console.log(1)",
                "assets/index-abc.css": b"body{}",
                "favicon.ico": b"\0",
            }
        )
    )
    cloudfront = FakeCloudFront()
    cloudformation = FakeCloudFormation("UPDATE_IN_PROGRESS")
    clients = {"s3": s3, "cloudfront": cloudfront, "cloudformation": cloudformation}
    monkeypatch.setattr(index, "client", lambda service: clients[service])
    return clients


def event(request: str = "Create", **props: Any) -> Dict[str, Any]:
    properties = {
        "SourceBucket": "artifacts",
        "AssetsKey": "lma/0.4.3/lma-ai-stack/ui-1234.zip",
        "WebAppBucket": "web",
        "DistributionId": "E1",
        "RuntimeConfig": dict(CONFIG),
    }
    properties.update(props)
    return {
        "RequestType": request,
        "StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/LMA-AI/uuid",
        "LogicalResourceId": "WebUIDeployment",
        "ResourceProperties": properties,
    }


def test_copies_bundle_writes_runtime_config_and_invalidates(fakes) -> None:
    result = index.handle(event())

    assert result["Status"] == index.SUCCESS
    keys = [put["Key"] for put in fakes["s3"].puts]
    assert sorted(keys) == sorted(
        [
            "index.html",
            "assets/index-abc.js",
            "assets/index-abc.css",
            "favicon.ico",
            "runtime-config.json",
        ]
    )
    # index.html goes last, after the config and every asset it names.
    assert keys[-2:] == ["runtime-config.json", "index.html"]
    assert all(put["Bucket"] == "web" for put in fakes["s3"].puts)
    assert fakes["cloudfront"].calls[0]["DistributionId"] == "E1"
    assert fakes["cloudfront"].calls[0]["InvalidationBatch"]["Paths"]["Items"] == ["/*"]
    assert result["Data"] == {"FileCount": "5", "InvalidationId": "I123"}


def test_runtime_config_is_json_of_the_property_values(fakes) -> None:
    index.handle(event())

    put = next(p for p in fakes["s3"].puts if p["Key"] == "runtime-config.json")
    assert json.loads(put["Body"]) == CONFIG
    assert put["ContentType"] == "application/json"
    assert put["CacheControl"] == "no-cache"


def test_content_types_and_cache_headers(fakes) -> None:
    index.handle(event())

    by_key = {p["Key"]: p for p in fakes["s3"].puts}
    assert by_key["assets/index-abc.js"]["ContentType"] == "text/javascript"
    assert by_key["assets/index-abc.css"]["ContentType"] == "text/css"
    assert by_key["index.html"]["ContentType"] == "text/html"
    assert by_key["index.html"]["CacheControl"] == "no-cache"
    assert "CacheControl" not in by_key["assets/index-abc.js"]


@pytest.mark.parametrize("name", ["../escape.js", "/abs.js", "a\\b.js", "a//b.js"])
def test_refuses_bundle_paths_outside_the_bucket_root(fakes, name: str) -> None:
    fakes["s3"].source = bundle({"index.html": b"x", name: b"y"})

    result = index.handle(event())

    assert result["Status"] == index.FAILED
    assert "unexpected path" in result["Reason"]
    assert fakes["s3"].puts == []


def test_refuses_bundle_without_index_or_with_its_own_runtime_config(fakes) -> None:
    fakes["s3"].source = bundle({"assets/a.js": b"x"})
    assert index.handle(event())["Status"] == index.FAILED

    fakes["s3"].source = bundle({"index.html": b"x", "runtime-config.json": b"{}"})
    assert "must not hold" in index.handle(event())["Reason"]


def test_refuses_runtime_config_with_non_string_values(fakes) -> None:
    result = index.handle(event(RuntimeConfig={"VITE_X": 1}))

    assert result["Status"] == index.FAILED
    assert "not a string" in result["Reason"]


def test_delete_is_a_no_op(fakes) -> None:
    result = index.handle(event("Delete"))

    assert result["Status"] == index.SUCCESS
    assert fakes["s3"].puts == []
    assert fakes["cloudfront"].calls == []


def test_failure_during_rollback_is_answered_with_success(fakes) -> None:
    fakes["s3"].fail_download = True
    fakes["cloudformation"].status = "UPDATE_ROLLBACK_IN_PROGRESS"

    result = index.handle(event("Update"))

    assert result["Status"] == index.SUCCESS
    assert "rollback" in result["Reason"]


def test_failure_on_forward_update_fails(fakes) -> None:
    fakes["s3"].fail_download = True

    assert index.handle(event("Update"))["Status"] == index.FAILED


def test_no_distribution_skips_invalidation(fakes) -> None:
    result = index.handle(event(DistributionId=""))

    assert result["Status"] == index.SUCCESS
    assert fakes["cloudfront"].calls == []


def test_physical_id_is_stable_per_stack_and_resource() -> None:
    assert index.physical_id(event()) == "LMA-AI-WebUIDeployment"
    assert index.physical_id({**event("Update"), "PhysicalResourceId": "kept"}) == "kept"


def test_text_files_are_served_as_utf8() -> None:
    assert index.content_type("THIRD-PARTY-LICENSES.txt") == "text/plain; charset=utf-8"
    assert index.content_type("robots.txt") == "text/plain; charset=utf-8"
