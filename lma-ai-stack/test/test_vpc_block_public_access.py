# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The capture path works where VPC Block Public Access is on (no AWS).

The WebSocket CloudFront distribution calls the transcriber's internet-facing
load balancer in the stack's public subnets, and the Virtual Participant live
view's distribution calls its own load balancer there. With VPC Block Public
Access (BPA) on, those calls are dropped unless the subnets are excluded.
Checked statically:

- the VPC stack creates an ``allow-bidirectional`` exclusion for each public
  subnet, and for nothing else (not the private subnets, not the VPC), gated on
  its ``CreateBlockPublicAccessExclusions`` parameter;
- the main stack declares ``CreateVpcBlockPublicAccessExclusions`` (default
  ``true``) and passes it to the VPC stack, which exists only when the stack
  creates its own VPC;
- the subnets that are excluded are the ones both load balancers are placed in;
- the transcriber load balancer's security group admits only the CloudFront
  origin-facing managed prefix list, found by a lookup function whose role is
  limited to that lookup and its own log group;
- the listener still forwards only requests that carry the distribution's
  origin header, and the distribution still sends it.

Run via ``make test-ai-stack`` or pytest directly.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN = REPO_ROOT / "lma-main.yaml"
VPC = REPO_ROOT / "lma-vpc-stack" / "template.yaml"
AI_STACK = REPO_ROOT / "lma-ai-stack" / "deployment" / "lma-ai-stack.yaml"
TRANSCRIBER = (
    REPO_ROOT / "lma-websocket-transcriber-stack" / "deployment" / "lma-websocket-transcriber.yaml"
)

EXCLUSION = "AWS::EC2::VPCBlockPublicAccessExclusion"
ORIGIN_FACING = "com.amazonaws.global.cloudfront.origin-facing"
LB_SG = "TranscribingWebsocketLoadBalancerSecurityGroup"


class _CfnLoader(yaml.SafeLoader):
    """YAML loader that tolerates CloudFormation short-form intrinsics."""


def _intrinsic(loader: yaml.Loader, tag_suffix: str, node: yaml.Node):  # noqa: ANN202
    name = f"Fn::{tag_suffix}" if tag_suffix != "Ref" else "Ref"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
        if name == "Fn::GetAtt":
            return {name: value.split(".", 1)}
        return {name: value}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _intrinsic)


def _load(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        return yaml.load(handle, Loader=_CfnLoader)  # noqa: S506 -- SafeLoader subclass


@pytest.fixture(scope="module")
def vpc() -> dict:
    return _load(VPC)


@pytest.fixture(scope="module")
def main() -> dict:
    return _load(MAIN)


@pytest.fixture(scope="module")
def transcriber() -> dict:
    return _load(TRANSCRIBER)


def _exclusions(template: dict) -> dict:
    return {
        name: res for name, res in template["Resources"].items() if res.get("Type") == EXCLUSION
    }


def test_vpc_stack_excludes_each_public_subnet_bidirectionally(vpc: dict) -> None:
    exclusions = _exclusions(vpc)
    subnets = sorted(
        res["Properties"].get("SubnetId", {}).get("Ref") for res in exclusions.values()
    )
    assert subnets == ["PublicSubnet1", "PublicSubnet2"]
    for name, res in exclusions.items():
        assert res["Properties"]["InternetGatewayExclusionMode"] == "allow-bidirectional", name
        assert "VpcId" not in res["Properties"], f"{name} must exclude a subnet, not the VPC"


def test_vpc_stack_exclusions_follow_their_parameter(vpc: dict) -> None:
    param = vpc["Parameters"]["CreateBlockPublicAccessExclusions"]
    # A direct use of the VPC template changes nothing unless asked to.
    assert param["Default"] == "false"
    assert sorted(param["AllowedValues"]) == ["false", "true"]
    condition = vpc["Conditions"]["ShouldCreateBlockPublicAccessExclusions"]
    assert condition == {"Fn::Equals": [{"Ref": "CreateBlockPublicAccessExclusions"}, "true"]}
    for name, res in _exclusions(vpc).items():
        assert res.get("Condition") == "ShouldCreateBlockPublicAccessExclusions", name


def test_public_subnets_hold_the_only_internet_routes(vpc: dict) -> None:
    """The excluded subnets are the ones routed to the internet gateway.

    The private subnets route through the NAT gateways and are not excluded, so
    BPA continues to apply to the subnets the tasks run in.
    """
    resources = vpc["Resources"]
    igw_tables = {
        res["Properties"]["RouteTableId"]["Ref"]
        for res in resources.values()
        if res.get("Type") == "AWS::EC2::Route" and "GatewayId" in res["Properties"]
    }
    igw_subnets = sorted(
        res["Properties"]["SubnetId"]["Ref"]
        for res in resources.values()
        if res.get("Type") == "AWS::EC2::SubnetRouteTableAssociation"
        and res["Properties"]["RouteTableId"]["Ref"] in igw_tables
    )
    excluded = sorted(res["Properties"]["SubnetId"]["Ref"] for res in _exclusions(vpc).values())
    assert igw_subnets == excluded == ["PublicSubnet1", "PublicSubnet2"]


def test_main_stack_passes_the_exclusion_parameter_to_the_vpc_stack(main: dict) -> None:
    param = main["Parameters"]["CreateVpcBlockPublicAccessExclusions"]
    assert param["Default"] == "true"
    assert sorted(param["AllowedValues"]) == ["false", "true"]
    vpc_stack = main["Resources"]["VPCSTACK"]
    # The VPC stack, and so the exclusions, exist only for a VPC the stack creates.
    assert vpc_stack["Condition"] == "ShouldCreateVPC"
    assert vpc_stack["Properties"]["Parameters"]["CreateBlockPublicAccessExclusions"] == {
        "Ref": "CreateVpcBlockPublicAccessExclusions"
    }
    groups = main["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"]
    vpc_group = next(g for g in groups if g["Label"]["default"] == "VPC Configuration")
    assert "CreateVpcBlockPublicAccessExclusions" in vpc_group["Parameters"]


@pytest.mark.parametrize("stack", ["WEBSOCKETTRANSCRIBERSTACK", "AISTACK"])
def test_load_balancers_are_placed_in_the_excluded_subnets(main: dict, stack: str) -> None:
    params = main["Resources"][stack]["Properties"]["Parameters"]
    for subnet in ("PublicSubnet1", "PublicSubnet2"):
        assert params[subnet] == {
            "Fn::If": [
                "ShouldCreateVPC",
                {"Fn::GetAtt": ["VPCSTACK", f"Outputs.{subnet}"]},
                {"Ref": subnet},
            ]
        }, f"{stack} {subnet}"


def test_vpc_stack_outputs_the_excluded_subnets(vpc: dict) -> None:
    for subnet in ("PublicSubnet1", "PublicSubnet2"):
        assert vpc["Outputs"][subnet]["Value"] == {"Ref": subnet}


def test_transcriber_load_balancer_is_in_the_public_subnets(transcriber: dict) -> None:
    lb = transcriber["Resources"]["TranscribingWebsocketLoadBalancer"]["Properties"]
    assert lb["Subnets"] == [{"Ref": "PublicSubnet1"}, {"Ref": "PublicSubnet2"}]


def test_vnc_load_balancer_is_in_the_public_subnets() -> None:
    ai = _load(AI_STACK)
    lb = ai["Resources"]["VNCALB"]["Properties"]
    assert lb["Subnets"] == [{"Ref": "PublicSubnet1"}, {"Ref": "PublicSubnet2"}]


def test_transcriber_load_balancer_admits_only_cloudfront_origin_facing_addresses(
    transcriber: dict,
) -> None:
    resources = transcriber["Resources"]
    ingress = resources[LB_SG]["Properties"]["SecurityGroupIngress"]
    assert ingress == [
        {
            "SourcePrefixListId": {
                "Fn::GetAtt": ["CloudFrontOriginFacingPrefixList", "PrefixListId"]
            },
            "Description": "Allow HTTP from CloudFront origin-facing addresses",
            "FromPort": 80,
            "IpProtocol": "tcp",
            "ToPort": 80,
        }
    ]
    # No separate ingress rule widens it.
    for name, res in resources.items():
        if res.get("Type") != "AWS::EC2::SecurityGroupIngress":
            continue
        group = res["Properties"]["GroupId"]
        assert group != {"Fn::GetAtt": [LB_SG, "GroupId"]}, name
        assert group != {"Ref": LB_SG}, name


def test_prefix_list_lookup_finds_the_cloudfront_origin_facing_list(transcriber: dict) -> None:
    resources = transcriber["Resources"]
    custom = resources["CloudFrontOriginFacingPrefixList"]
    assert custom["Properties"]["ServiceToken"] == {
        "Fn::GetAtt": ["CloudFrontPrefixListLookupFunction", "Arn"]
    }
    code = resources["CloudFrontPrefixListLookupFunction"]["Properties"]["Code"]["ZipFile"]
    assert f'"{ORIGIN_FACING}"' in code
    assert "prefix-list-name" in code
    assert '{"PrefixListId": prefix_list_id}' in code


def test_prefix_list_lookup_role_is_limited_to_the_lookup(transcriber: dict) -> None:
    role = transcriber["Resources"]["CloudFrontPrefixListLookupRole"]["Properties"]
    assert role["PermissionsBoundary"] == {
        "Fn::If": [
            "HasPermissionsBoundary",
            {"Ref": "PermissionsBoundaryArn"},
            {"Ref": "AWS::NoValue"},
        ]
    }
    for arn in role.get("ManagedPolicyArns", []):
        assert "${AWS::Partition}" in arn["Fn::Sub"], arn
    actions = set()
    for policy in role["Policies"]:
        for statement in policy["PolicyDocument"]["Statement"]:
            assert statement["Effect"] == "Allow"
            names = statement["Action"]
            actions.update([names] if isinstance(names, str) else names)
            if statement["Resource"] == "*":
                assert statement["Action"] == ["ec2:DescribeManagedPrefixLists"]
            else:
                assert statement["Resource"] == {
                    "Fn::GetAtt": ["CloudFrontPrefixListLookupFunctionLogGroup", "Arn"]
                }
    assert actions == {
        "ec2:DescribeManagedPrefixLists",
        "logs:CreateLogStream",
        "logs:PutLogEvents",
    }


def test_listener_forwards_only_requests_with_the_origin_header(transcriber: dict) -> None:
    resources = transcriber["Resources"]
    header_name = {"Fn::Sub": "{{resolve:secretsmanager:${CustomHeaderNameSecret}::headersecret}}"}
    header_value = {
        "Fn::Sub": "{{resolve:secretsmanager:${CustomHeaderValueSecret}::headersecret}}"
    }
    forwarding = [
        res
        for res in resources.values()
        if res.get("Type") == "AWS::ElasticLoadBalancingV2::ListenerRule"
        and any(a["Type"] == "forward" for a in res["Properties"]["Actions"])
    ]
    assert forwarding, "no listener rule forwards to the transcriber"
    for rule in forwarding:
        headers = [
            c["HttpHeaderConfig"]
            for c in rule["Properties"]["Conditions"]
            if c["Field"] == "http-header"
        ]
        assert headers == [{"HttpHeaderName": header_name, "Values": [header_value]}]
    listener = resources["TranscribingWebsocketLoadBalancerListener"]["Properties"]
    assert listener["DefaultActions"][0]["Type"] == "fixed-response"
    origins = resources["WebSocketCloudFrontDistribution"]["Properties"]["DistributionConfig"][
        "Origins"
    ]
    assert origins[0]["OriginCustomHeaders"] == [
        {"HeaderName": header_name, "HeaderValue": header_value}
    ]


class _FakeCfnResponse(types.ModuleType):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"

    def __init__(self) -> None:
        super().__init__("cfnresponse")
        self.sent: list[dict] = []

    def send(  # pylint: disable=too-many-arguments
        self,
        event,
        context,
        status,
        data,
        physicalResourceId=None,
        reason=None,  # noqa: N803,ARG002
    ):
        self.sent.append(
            {"status": status, "data": data, "physical_id": physicalResourceId, "reason": reason}
        )


class _FakeEc2:
    def __init__(self, prefix_lists: list[dict]) -> None:
        self.prefix_lists = prefix_lists
        self.filters: list = []

    def describe_managed_prefix_lists(self, Filters):  # noqa: N803
        self.filters.append(Filters)
        return {"PrefixLists": self.prefix_lists}


def _run_lookup(transcriber: dict, monkeypatch: pytest.MonkeyPatch, event: dict, ec2: _FakeEc2):
    cfnresponse = _FakeCfnResponse()
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda service: ec2  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "cfnresponse", cfnresponse)
    code = transcriber["Resources"]["CloudFrontPrefixListLookupFunction"]["Properties"]["Code"][
        "ZipFile"
    ]
    namespace: dict = {}
    # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
    exec(compile(code, "prefix_list_lookup", "exec"), namespace)  # noqa: S102 -- template's own code
    namespace["handler"](event, None)
    return cfnresponse.sent


@pytest.mark.parametrize("request_type", ["Create", "Update"])
def test_prefix_list_lookup_returns_the_list_id(
    transcriber: dict, monkeypatch: pytest.MonkeyPatch, request_type: str
) -> None:
    ec2 = _FakeEc2([{"PrefixListId": "pl-0123456789abcdef0", "PrefixListName": ORIGIN_FACING}])
    sent = _run_lookup(transcriber, monkeypatch, {"RequestType": request_type}, ec2)
    assert ec2.filters == [[{"Name": "prefix-list-name", "Values": [ORIGIN_FACING]}]]
    assert sent == [
        {
            "status": "SUCCESS",
            "data": {"PrefixListId": "pl-0123456789abcdef0"},
            "physical_id": "pl-0123456789abcdef0",
            "reason": None,
        }
    ]


def test_prefix_list_lookup_fails_when_the_list_is_missing(
    transcriber: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _run_lookup(transcriber, monkeypatch, {"RequestType": "Create"}, _FakeEc2([]))
    assert len(sent) == 1
    assert sent[0]["status"] == "FAILED"
    assert ORIGIN_FACING in sent[0]["reason"]


def test_prefix_list_lookup_delete_calls_nothing(
    transcriber: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    ec2 = _FakeEc2([])
    sent = _run_lookup(
        transcriber,
        monkeypatch,
        {"RequestType": "Delete", "PhysicalResourceId": "pl-0123456789abcdef0"},
        ec2,
    )
    assert not ec2.filters
    assert [s["status"] for s in sent] == ["SUCCESS"]
    assert sent[0]["physical_id"] == "pl-0123456789abcdef0"
