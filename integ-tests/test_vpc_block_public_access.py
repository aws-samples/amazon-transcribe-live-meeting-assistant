# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A deployed stack's public subnets are excluded from VPC Block Public Access.

Read-only: CloudFormation and EC2 describe calls, no writes. Where the stack
created its own VPC with ``CreateVpcBlockPublicAccessExclusions`` true, both
public subnets carry an active ``allow-bidirectional`` exclusion and no other
subnet of the VPC does; and the transcriber load balancer's security group
admits only the CloudFront origin-facing prefix list. Whether the WebSocket
endpoint answers through CloudFront is checked by test_response_headers.py,
which opens it without a token. The template side is pinned by
lma-ai-stack/test/test_vpc_block_public_access.py.

A stack that uses an existing VPC, or that set the parameter to false, skips
the exclusion checks.
"""

from __future__ import annotations

import boto3
import pytest

ORIGIN_FACING = "com.amazonaws.global.cloudfront.origin-facing"
ACTIVE = {"create-complete", "update-complete"}


def _parameters(cfn, stack: str) -> dict[str, str]:
    described = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    return {p["ParameterKey"]: p.get("ParameterValue", "") for p in described.get("Parameters", [])}


def _physical(cfn, stack: str, logical_id: str) -> str:
    detail = cfn.describe_stack_resource(StackName=stack, LogicalResourceId=logical_id)
    return detail["StackResourceDetail"]["PhysicalResourceId"]


@pytest.fixture(scope="module")
def session(region: str | None):
    return boto3.Session(region_name=region)


@pytest.fixture(scope="module")
def cfn(session):
    return session.client("cloudformation")


@pytest.fixture(scope="module")
def ec2(session):
    return session.client("ec2")


def test_public_subnets_have_active_bidirectional_exclusions(cfn, ec2, stack_name: str) -> None:
    params = _parameters(cfn, stack_name)
    if params.get("UseExistingVPC") == "true":
        pytest.skip("the stack uses an existing VPC; LMA does not create exclusions for it")
    if params.get("CreateVpcBlockPublicAccessExclusions", "true") != "true":
        pytest.skip("CreateVpcBlockPublicAccessExclusions is false on this stack")
    vpc_stack = _physical(cfn, stack_name, "VPCSTACK")
    public = {_physical(cfn, vpc_stack, f"PublicSubnet{i}") for i in (1, 2)}
    vpc_id = _physical(cfn, vpc_stack, "VPC")
    in_vpc = {
        subnet["SubnetId"]
        for page in ec2.get_paginator("describe_subnets").paginate(
            Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
        )
        for subnet in page["Subnets"]
    }
    others_in_vpc = in_vpc - public
    exclusion_ids = [
        _physical(cfn, vpc_stack, f"PublicSubnet{i}BlockPublicAccessExclusion") for i in (1, 2)
    ]
    found = ec2.describe_vpc_block_public_access_exclusions(ExclusionIds=exclusion_ids)[
        "VpcBlockPublicAccessExclusions"
    ]
    assert len(found) == 2
    excluded = set()
    for exclusion in found:
        assert exclusion["State"] in ACTIVE, exclusion
        assert exclusion["InternetGatewayExclusionMode"] == "allow-bidirectional", exclusion
        excluded.add(exclusion["ResourceArn"].rsplit("/", 1)[-1])
    assert excluded == public

    # Nothing else in the stack's VPC is excluded by anyone: no other subnet
    # (the private subnets, where the tasks run, or any added later), and not
    # the VPC itself.
    every = []
    paginator_args: dict = {"MaxResults": 50}
    while True:
        page = ec2.describe_vpc_block_public_access_exclusions(**paginator_args)
        every.extend(page["VpcBlockPublicAccessExclusions"])
        if not page.get("NextToken"):
            break
        paginator_args["NextToken"] = page["NextToken"]
    live = [e for e in every if e["State"] in ACTIVE]
    others = {e["ResourceArn"].rsplit("/", 1)[-1] for e in live} & (others_in_vpc | {vpc_id})
    assert not others, f"unexpected exclusions in the stack's VPC: {sorted(others)}"


def test_transcriber_load_balancer_admits_only_cloudfront(cfn, ec2, stack_name: str) -> None:
    transcriber = _physical(cfn, stack_name, "WEBSOCKETTRANSCRIBERSTACK")
    group_id = _physical(cfn, transcriber, "TranscribingWebsocketLoadBalancerSecurityGroup")
    group = ec2.describe_security_groups(GroupIds=[group_id])["SecurityGroups"][0]
    origin_facing = ec2.describe_managed_prefix_lists(
        Filters=[{"Name": "prefix-list-name", "Values": [ORIGIN_FACING]}]
    )["PrefixLists"][0]["PrefixListId"]
    assert group["IpPermissions"], "the load balancer security group admits nothing"
    for permission in group["IpPermissions"]:
        assert not permission.get("IpRanges"), permission
        assert not permission.get("Ipv6Ranges"), permission
        assert not permission.get("UserIdGroupPairs"), permission
        assert [p["PrefixListId"] for p in permission["PrefixListIds"]] == [origin_facing]
        assert (permission["FromPort"], permission["ToPort"]) == (80, 80)
