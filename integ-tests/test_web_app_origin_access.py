# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How the deployed web app distribution reads its S3 bucket.

Reads the AI stack's web app bucket policy and distribution, and requests the
web UI through CloudFront:

- the distribution's S3 origins use origin access control and no origin access
  identity;
- the bucket policy allows the CloudFront service principal on behalf of this
  stack's distribution only, and grants no origin access identity;
- the web UI and a key that does not exist are both answered 200 with HTML (a
  missing key is answered with ``index.html``), so the distribution reads the
  bucket through the policy.

lma-ai-stack/test/test_web_app_origin_access.py pins the same in the template.
Needs CloudFormation, CloudFront and S3 bucket policy read access.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid

import boto3
import pytest

TIMEOUT = 30


def _get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as response:  # nosec B310 - https stack endpoint
            return response.status, response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("Content-Type", "")


@pytest.fixture(scope="module")
def web_app(client) -> dict:
    session = boto3.Session(region_name=client.region)
    cfn = session.client("cloudformation")
    ai_stack = cfn.describe_stack_resource(
        StackName=client.stack_name, LogicalResourceId="AISTACK"
    )["StackResourceDetail"]["PhysicalResourceId"]

    def physical(logical_id: str) -> str:
        return cfn.describe_stack_resource(StackName=ai_stack, LogicalResourceId=logical_id)[
            "StackResourceDetail"
        ]["PhysicalResourceId"]

    bucket = physical("WebAppBucket")
    distribution_id = physical("WebAppCloudFrontDistribution")
    account = session.client("sts").get_caller_identity()["Account"]
    policy = json.loads(session.client("s3").get_bucket_policy(Bucket=bucket)["Policy"])
    config = session.client("cloudfront").get_distribution_config(Id=distribution_id)[
        "DistributionConfig"
    ]
    resources = [
        r["LogicalResourceId"]
        for page in cfn.get_paginator("list_stack_resources").paginate(StackName=ai_stack)
        for r in page["StackResourceSummaries"]
    ]
    return {
        "bucket": bucket,
        "distribution_arn": f"arn:aws:cloudfront::{account}:distribution/{distribution_id}",
        "statements": policy["Statement"],
        "config": config,
        "resources": resources,
    }


def test_s3_origins_use_origin_access_control_only(web_app) -> None:
    s3_origins = [
        o
        for o in web_app["config"]["Origins"]["Items"]
        if o["DomainName"].startswith(web_app["bucket"] + ".")
    ]
    assert s3_origins, "the distribution has no origin on the web app bucket"
    for origin in s3_origins:
        assert origin.get("OriginAccessControlId"), origin
        assert origin["S3OriginConfig"]["OriginAccessIdentity"] == "", origin


def test_bucket_policy_allows_only_this_distribution(web_app) -> None:
    allows = [s for s in web_app["statements"] if s["Effect"] == "Allow"]
    assert len(allows) == 1, allows
    principal = allows[0]["Principal"]
    # The suffix is the partition's (AWS::URLSuffix in the template).
    assert list(principal) == ["Service"] and principal["Service"].startswith("cloudfront."), (
        principal
    )
    condition = allows[0]["Condition"]
    operators = [
        op
        for op in ("ArnLike", "ArnEquals", "StringEquals")
        if "aws:SourceArn" in condition.get(op, {})
    ]
    assert operators, f"no aws:SourceArn condition: {condition}"
    source = condition[operators[0]]["aws:SourceArn"]
    # Compared without the partition, which the policy names and the ARN built here assumes.
    assert source.split(":", 2)[2] == web_app["distribution_arn"].split(":", 2)[2], source
    assert "CanonicalUser" not in json.dumps(web_app["statements"])


def test_no_origin_access_identity_resource(web_app) -> None:
    assert "CloudFrontOriginAccessIdentity" not in web_app["resources"]


def test_web_ui_and_a_missing_key_are_served(outputs) -> None:
    url = (outputs.get("ApplicationCloudfrontEndpoint") or "").rstrip("/")
    assert url, "stack has no ApplicationCloudfrontEndpoint output"
    status, content_type = _get(url + "/")
    assert (status, content_type.split(";")[0]) == (200, "text/html")
    # A key never requested before misses the cache, so the edge asks the bucket.
    status, content_type = _get(f"{url}/integ-missing-{uuid.uuid4().hex}.txt")
    assert (status, content_type.split(";")[0]) == (200, "text/html")
