# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the deploy-time function that adds a stack's configuration to a zip.

The module is inlined verbatim into the browser extension and desktop app
templates, so these tests also check that it imports nothing but the standard
library and boto3.
"""

from __future__ import annotations

import ast
import io
import json
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from lma_sdk._core import package_stamper

SOURCE = Path(package_stamper.__file__)


def make_zip(files: Dict[str, bytes], modes: Dict[str, int] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in files.items():
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 2, 3, 4, 6))
            info.external_attr = (modes or {}).get(name, 0o644) << 16
            archive.writestr(info, body)
    return buffer.getvalue()


class FakeS3:
    def __init__(self, objects: Dict[str, bytes]):
        self.objects = objects
        self.uploads: Dict[str, bytes] = {}
        self.extra: Dict[str, Any] = {}

    def download_file(self, bucket: str, key: str, path: str) -> None:
        Path(path).write_bytes(self.objects[f"{bucket}/{key}"])

    def upload_file(self, path: str, bucket: str, key: str, ExtraArgs: Dict[str, Any]) -> None:  # noqa: N803
        self.uploads[f"{bucket}/{key}"] = Path(path).read_bytes()
        self.extra[f"{bucket}/{key}"] = ExtraArgs


class FakeCloudFront:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def create_invalidation(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        return {}


class FakeCloudFormation:
    status = "UPDATE_IN_PROGRESS"

    def describe_stacks(self, StackName: str) -> Dict[str, Any]:  # noqa: N803
        return {"Stacks": [{"StackStatus": self.status}]}


CONFIG = {
    "wssEndpoint": "wss://d1.cloudfront.net/api/v1/ws",
    "recordingMessage": 'This meeting is "being" transcribed\nby LMA',
}


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch):
    s3 = FakeS3(
        {
            "art/p/ext.zip": make_zip({"manifest.json": b"{}", "lma_config.json": b"stale"}),
            "art/p/macos.zip": make_zip(
                {"install-macos.sh": b"#!/bin/sh\n", "Sources/main.swift": b"x"},
                {"install-macos.sh": 0o755},
            ),
        }
    )
    fakes = {"s3": s3, "cloudfront": FakeCloudFront(), "cloudformation": FakeCloudFormation()}
    monkeypatch.setattr(package_stamper, "client", lambda service: fakes[service])
    return fakes


def event(request: str = "Create", **props: Any) -> Dict[str, Any]:
    properties: Dict[str, Any] = {
        "SourceBucket": "art",
        "TargetBucket": "web",
        "DistributionId": "E1",
        "Config": dict(CONFIG),
        "Packages": [
            {"SourceKey": "p/ext.zip", "TargetKey": "ext-v1.zip", "ConfigName": "lma_config.json"},
            {"SourceKey": "p/macos.zip", "TargetKey": "mac-v1.zip", "ConfigName": "lma-config.json"},
        ],
    }
    properties.update(props)
    return {
        "RequestType": request,
        "StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/LMA-EXT/uuid",
        "LogicalResourceId": "ExtensionPackage",
        "ResourceProperties": properties,
    }


def read(blob: bytes) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(blob))


def test_adds_config_as_valid_json_including_quotes_and_newlines(clients) -> None:
    result = package_stamper.handle(event())

    assert result["Status"] == package_stamper.SUCCESS
    extension = read(clients["s3"].uploads["web/ext-v1.zip"])
    assert json.loads(extension.read("lma_config.json")) == CONFIG
    assert extension.namelist().count("lma_config.json") == 1
    assert extension.read("manifest.json") == b"{}"
    assert clients["s3"].extra["web/ext-v1.zip"] == {"ContentType": "application/zip"}


def test_copies_other_entries_with_their_permissions(clients) -> None:
    package_stamper.handle(event())

    mac = read(clients["s3"].uploads["web/mac-v1.zip"])
    assert json.loads(mac.read("lma-config.json")) == CONFIG
    info = mac.getinfo("install-macos.sh")
    assert info.external_attr >> 16 == 0o755
    assert info.date_time == (2020, 1, 2, 3, 4, 6)


def test_invalidates_only_the_written_downloads(clients) -> None:
    package_stamper.handle(event())

    batch = clients["cloudfront"].calls[0]["InvalidationBatch"]
    assert batch["Paths"] == {"Quantity": 2, "Items": ["/ext-v1.zip", "/mac-v1.zip"]}


@pytest.mark.parametrize(
    "props",
    [
        {"Config": {"a": 1}},
        {"Config": {}},
        {"Packages": []},
        {"Packages": [{"SourceKey": "p/ext.zip", "TargetKey": "x.zip", "ConfigName": "../c.json"}]},
        {"TargetBucket": ""},
    ],
)
def test_refuses_malformed_properties(clients, props: Dict[str, Any]) -> None:
    assert package_stamper.handle(event(**props))["Status"] == package_stamper.FAILED
    assert clients["s3"].uploads == {}


def test_delete_is_a_no_op(clients) -> None:
    assert package_stamper.handle(event("Delete"))["Status"] == package_stamper.SUCCESS
    assert clients["s3"].uploads == {}


def test_update_failure_during_rollback_is_answered_with_success(clients) -> None:
    clients["cloudformation"].status = "UPDATE_ROLLBACK_IN_PROGRESS"
    missing = event("Update", Packages=[{"SourceKey": "p/gone.zip", "TargetKey": "x.zip", "ConfigName": "c.json"}])

    assert package_stamper.handle(missing)["Status"] == package_stamper.SUCCESS


def test_update_failure_on_a_forward_update_fails(clients) -> None:
    missing = event("Update", Packages=[{"SourceKey": "p/gone.zip", "TargetKey": "x.zip", "ConfigName": "c.json"}])

    assert package_stamper.handle(missing)["Status"] == package_stamper.FAILED


def test_imports_only_the_standard_library_and_boto3() -> None:
    allowed = {"json", "logging", "os", "tempfile", "time", "urllib", "zipfile", "boto3"}
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= allowed, imported - allowed


def test_source_is_ascii_for_inlining() -> None:
    SOURCE.read_bytes().decode("ascii")
