# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed buckets' lifecycle rules delete what they expire.

See docs/privacy-and-data-handling.md.

Read-only, seconds, runs against any stack:

``test_logging_bucket_deletes_access_logs_after_180_days``
    The logging bucket (S3 server access logs and both CloudFront distributions'
    access logs) is versioned, expires log files after 180 days, and removes
    noncurrent versions a day after they stop being current and delete markers
    with no version left behind them, so an expired log file is deleted rather
    than kept behind a delete marker.
``test_recordings_bucket_follows_the_retention_parameters``
    Where the stack created the recordings bucket, its audio and video rules
    expire objects after ``AudioRecordingExpirationInDays`` and it has the same
    noncurrent version and delete marker rule.

The first test reports the logging bucket on a stack last updated before the
noncurrent version rule was added, until the stack is updated.
"""

from __future__ import annotations

import boto3
import pytest


def _stack(cfn, stack_name: str) -> tuple[dict, dict]:
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    parameters = {p["ParameterKey"]: p.get("ParameterValue") for p in stack.get("Parameters", [])}
    resources: dict = {}
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack_name):
        for r in page["StackResourceSummaries"]:
            resources[r["LogicalResourceId"]] = r["PhysicalResourceId"]
    return parameters, resources


@pytest.fixture(scope="module")
def deployment(stack_name: str, region: str | None) -> dict:
    session = boto3.Session(region_name=region)
    parameters, resources = _stack(session.client("cloudformation"), stack_name)
    return {"parameters": parameters, "resources": resources, "s3": session.client("s3")}


def _rules(s3, bucket: str) -> dict[str, dict]:
    rules = s3.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    return {rule["ID"]: rule for rule in rules}


def _whole_bucket(rule: dict) -> bool:
    """A rule with no prefix, tag or size filter applies to every object."""
    prefix = rule.get("Prefix", "")
    filt = rule.get("Filter") or {}
    return not prefix and not any(filt.get(k) for k in ("Prefix", "Tag", "And", "ObjectSizeGreaterThan"))


def _assert_noncurrent_versions_and_markers_removed(rules: dict[str, dict], bucket: str) -> None:
    rule = rules.get("ExpireNoncurrentVersions")
    assert rule, f"{bucket} has no ExpireNoncurrentVersions rule: {sorted(rules)}"
    assert rule["Status"] == "Enabled", rule
    assert _whole_bucket(rule), rule
    assert rule.get("NoncurrentVersionExpiration", {}).get("NoncurrentDays") == 1, rule
    assert rule.get("Expiration", {}).get("ExpiredObjectDeleteMarker") is True, rule


def test_logging_bucket_deletes_access_logs_after_180_days(deployment: dict) -> None:
    bucket = deployment["resources"].get("LoggingBucket")
    assert bucket, "the stack has no LoggingBucket"
    s3 = deployment["s3"]
    assert s3.get_bucket_versioning(Bucket=bucket).get("Status") == "Enabled"
    rules = _rules(s3, bucket)
    logs = rules.get("DeleteOldLogs")
    assert logs and logs["Status"] == "Enabled", rules
    assert _whole_bucket(logs), logs
    assert logs["Expiration"]["Days"] == 180, logs
    _assert_noncurrent_versions_and_markers_removed(rules, bucket)


def test_recordings_bucket_follows_the_retention_parameters(deployment: dict) -> None:
    bucket = deployment["resources"].get("RecordingsBucket")
    if not bucket:
        pytest.skip("the stack uses an existing recordings bucket, whose lifecycle it does not set")
    days = int(float(deployment["parameters"]["AudioRecordingExpirationInDays"]))
    rules = _rules(deployment["s3"], bucket)
    for rule_id in ("AudioRetention", "VideoRetention"):
        assert rules[rule_id]["Status"] == "Enabled", rules[rule_id]
        assert rules[rule_id]["Expiration"]["Days"] == days, rules[rule_id]
    _assert_noncurrent_versions_and_markers_removed(rules, bucket)
