# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every name a template gives a resource fits its service's limit.

`lma-main.yaml` refuses, at the start of a deployment, a stack name longer than
`IsStacknameLengthOK`'s `MaxLength`. Every name a template sets explicitly that
is built from a stack name has to fit its service's limit for any stack name
that check lets through; a name that does not fails mid-deployment, after much
of the stack has been created, and rolls the whole stack back.

A nested stack's name is `<parent stack name>-<logical id>-<suffix>`, where
CloudFormation's random suffix is 12 or 13 characters, so a name built from a
nested stack's `${AWS::StackName}` is longer than one built from the root's by
the logical id and 15 characters at each level.

These tests walk `lma-main.yaml` and every nested template it instantiates (and
the ones they instantiate in turn), take the longest value each explicit name
can have, and hold it to the limit of the property it is written to:

* `${AWS::StackName}` is the longest name of that stack: the root's
  `MaxLength`, plus 15 characters and the logical id for each nesting level;
* a parameter is the longest value its parent passes for it, or, where the
  parent does not pass it, its default (or its `MaxLength` or longest allowed
  value, for one the deployer sets);
* `!If` and `!FindInMap` take their longest branch or entry, except that a
  branch that is only a deployer's own value (a root parameter with no
  `MaxLength`) is left to the service to check;
* `AWS::Region`, `AWS::AccountId`, `AWS::Partition` and `AWS::URLSuffix` take
  their longest values in any partition;
* a custom resource's output is bounded by `CUSTOM_RESOURCE_OUTPUTS`.

A name the walk cannot bound (an attribute of a resource, a deployer's value on
its own) is reported by `test_every_explicit_name_can_be_bounded` unless it is
listed in `UNBOUNDED_NAMES` with the reason it cannot be too long.

The usual way to make a name fit is to build it from the root stack's name,
which `lma-main.yaml` passes its nested templates as `LMAStackName`, rather
than from the nested stack's `${AWS::StackName}`. A new name replaces the
resource on the next update; a function that is a custom resource's
`ServiceToken` needs that custom resource to take a new logical id as well,
since CloudFormation refuses to change a custom resource's `ServiceToken`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from ai_stack_templates import NESTED_STACK_TYPE, load

REPO = Path(__file__).resolve().parents[2]
MAIN = REPO / "lma-main.yaml"

#: The source of each template `lma-main.yaml` nests, by the logical id of its
#: stack resource. `publish.sh` uploads each under another name, so the published
#: `TemplateURL` does not say where its source is.
MAIN_NESTED_SOURCES = {
    "LLMTEMPLATESTACK": "lma-llm-template-setup-stack/deployment/llm-template-setup.yaml",
    "CHATBUTTONCONFIGSTACK": "lma-chat-button-config-stack/deployment/chat-button-config.yaml",
    "NOVASONICONFIGSTACK": "lma-nova-sonic-config-stack/deployment/nova-sonic-config.yaml",
    "COGNITOSTACK": "lma-cognito-stack/deployment/lma-cognito-stack.yaml",
    "AISTACK": "lma-ai-stack/deployment/lma-ai-stack.yaml",
    "BEDROCKKB": "lma-bedrockkb-stack/template.yaml",
    "TRANSCRIPTBEDROCKKB": "lma-bedrockkb-stack/template.yaml",
    "MEETINGASSISTSETUP": "lma-meetingassist-setup-stack/template.yaml",
    "VPCSTACK": "lma-vpc-stack/template.yaml",
    "ASRMICROVMSTACK": "lma-asr-microvm-stack/template.yaml",
    "WEBSOCKETTRANSCRIBERSTACK": (
        "lma-websocket-transcriber-stack/deployment/lma-websocket-transcriber.yaml"
    ),
    "VIRTUALPARTICIPANTSTACK": "lma-virtual-participant-stack/template.yaml",
    "BROWSEREXTENSIONSTACK": "lma-browser-extension-stack/template.yaml",
    "DESKTOPCAPTUREAPPSTACK": "lma-desktop-capture-app-stack/template.yaml",
}

#: The longest random suffix CloudFormation appends to a nested stack's name.
NESTED_SUFFIX = 13

#: The length of the UUID that ends a stack id.
STACK_ID_UUID = 36

#: The longest value of each pseudo parameter in any partition.
PSEUDO_PARAMETERS = {
    "AWS::Region": len("ap-southeast-1"),
    "AWS::AccountId": 12,
    "AWS::Partition": len("aws-us-gov"),
    "AWS::URLSuffix": len("amazonaws.com.cn"),
}

#: The longest each named property may be, by resource type. A property path is
#: dotted; `[]` steps into every item of a list.
NAME_LIMITS: dict[str, dict[str, int]] = {
    "AWS::Lambda::Function": {"FunctionName": 64},
    "AWS::Serverless::Function": {"FunctionName": 64},
    "AWS::Lambda::LayerVersion": {"LayerName": 140},
    "AWS::Serverless::LayerVersion": {"LayerName": 140},
    "AWS::IAM::Role": {"RoleName": 64, "Policies[].PolicyName": 128},
    "AWS::IAM::ManagedPolicy": {"ManagedPolicyName": 128},
    "AWS::IAM::Policy": {"PolicyName": 128},
    "AWS::IAM::InstanceProfile": {"InstanceProfileName": 128},
    "AWS::Logs::LogGroup": {"LogGroupName": 512},
    "AWS::Logs::MetricFilter": {"FilterName": 512},
    "AWS::S3::Bucket": {"BucketName": 63},
    "AWS::SQS::Queue": {"QueueName": 80},
    "AWS::SNS::Topic": {"TopicName": 256},
    "AWS::StepFunctions::StateMachine": {"StateMachineName": 80},
    "AWS::Serverless::StateMachine": {"Name": 80},
    "AWS::Events::Rule": {"Name": 64},
    "AWS::Events::EventBus": {"Name": 256},
    "AWS::Scheduler::ScheduleGroup": {"Name": 64},
    "AWS::Scheduler::Schedule": {"Name": 64, "GroupName": 64},
    "AWS::CodeBuild::Project": {"Name": 150},
    "AWS::DynamoDB::Table": {"TableName": 255},
    "AWS::Kinesis::Stream": {"Name": 128},
    "AWS::KinesisFirehose::DeliveryStream": {"DeliveryStreamName": 64},
    "AWS::ECS::Cluster": {"ClusterName": 255},
    "AWS::ECS::Service": {"ServiceName": 255},
    "AWS::ECS::TaskDefinition": {"Family": 255},
    "AWS::ECS::CapacityProvider": {"Name": 255},
    "AWS::ECR::Repository": {"RepositoryName": 256},
    "AWS::ElasticLoadBalancingV2::LoadBalancer": {"Name": 32},
    "AWS::ElasticLoadBalancingV2::TargetGroup": {"Name": 32},
    "AWS::EC2::LaunchTemplate": {"LaunchTemplateName": 128},
    "AWS::EC2::SecurityGroup": {"GroupName": 255},
    "AWS::AutoScaling::AutoScalingGroup": {"AutoScalingGroupName": 255},
    "AWS::Cognito::UserPool": {"UserPoolName": 128},
    "AWS::Cognito::UserPoolClient": {"ClientName": 128},
    "AWS::Cognito::UserPoolDomain": {"Domain": 63},
    "AWS::Cognito::IdentityPool": {"IdentityPoolName": 128},
    "AWS::Cognito::UserPoolGroup": {"GroupName": 128},
    "AWS::KMS::Alias": {"AliasName": 256},
    "AWS::SecretsManager::Secret": {"Name": 512},
    "AWS::SSM::Parameter": {"Name": 1011},
    "AWS::CloudWatch::Alarm": {"AlarmName": 255},
    "AWS::CloudWatch::Dashboard": {"DashboardName": 255},
    "AWS::AppSync::GraphQLApi": {"Name": 65536},
    "AWS::Bedrock::KnowledgeBase": {"Name": 100},
    "AWS::Bedrock::DataSource": {"Name": 100},
    "AWS::Bedrock::Guardrail": {"Name": 50},
    "AWS::Bedrock::Agent": {"AgentName": 100},
    "AWS::OpenSearchServerless::Collection": {"Name": 32},
    "AWS::OpenSearchServerless::SecurityPolicy": {"Name": 32},
    "AWS::OpenSearchServerless::AccessPolicy": {"Name": 32},
    "AWS::WAFv2::WebACL": {"Name": 128},
    "AWS::WAFv2::IPSet": {"Name": 128},
    "AWS::CloudFront::ResponseHeadersPolicy": {"ResponseHeadersPolicyConfig.Name": 128},
    "AWS::CloudFront::CachePolicy": {"CachePolicyConfig.Name": 128},
    "AWS::CloudFront::OriginRequestPolicy": {"OriginRequestPolicyConfig.Name": 128},
    "AWS::CloudFront::OriginAccessControl": {"OriginAccessControlConfig.Name": 64},
    "AWS::CloudFront::Function": {"Name": 64},
    "AWS::ApiGateway::RestApi": {"Name": 1024},
    "AWS::ApiGatewayV2::Api": {"Name": 128},
    "AWS::Glue::Database": {"DatabaseInput.Name": 255},
    "AWS::Athena::WorkGroup": {"Name": 128},
    "AWS::AppSync::Api": {"Name": 50},
    "AWS::ApplicationAutoScaling::ScalingPolicy": {"PolicyName": 256},
    # The name pattern allows 48 letters or digits, each optionally followed by
    # one hyphen; 48 characters is the bound every name it accepts can reach.
    "AWS::BedrockAgentCore::Gateway": {"Name": 48},
    "AWS::Lambda::MicrovmImage": {"Name": 64},
    "AWS::S3Vectors::VectorBucket": {"VectorBucketName": 63},
    "AWS::S3Vectors::Index": {"IndexName": 63, "VectorBucketName": 63},
    "AWS::Lambda::NetworkConnector": {"Name": 64},
    "AWS::SSM::MaintenanceWindow": {"Name": 128},
    "AWS::SSM::MaintenanceWindowTarget": {"Name": 128},
    "AWS::SSM::MaintenanceWindowTask": {"Name": 128},
    "AWS::SSM::PatchBaseline": {"Name": 128},
    # Custom resources that create a function under the name they are given.
    "Custom::EdgeAuthFunction": {"FunctionName": 64},
}


class Unbounded(Exception):
    """A value whose longest length the walk cannot tell."""

    def __init__(self, message: str, deployer_supplied: bool = False):
        super().__init__(message)
        #: The value is a root stack parameter the deployer types in, with no
        #: `MaxLength`: the service checks it, and no template builds it.
        self.deployer_supplied = deployer_supplied


@dataclass
class Stack:
    """One stack of a deployment: its template and its longest possible name."""

    path: Path
    logical_path: str
    name_length: int
    template: dict
    parent: Stack | None = None
    passed: dict = field(default_factory=dict)
    children: dict[str, Stack] = field(default_factory=dict)


def _root_max_length() -> int:
    check = load(MAIN)["Resources"]["IsStacknameLengthOK"]["Properties"]
    assert check["InputString"] == {"Ref": "AWS::StackName"}
    return int(check["MaxLength"])


def _nested_source(stack: Stack, logical_id: str, resource: dict) -> Path | None:
    if stack.path == MAIN:
        return REPO / MAIN_NESTED_SOURCES[logical_id]
    url = (resource.get("Properties") or {}).get("TemplateURL")
    if isinstance(url, str) and not url.startswith(("https://", "s3://")):
        return (stack.path.parent / url).resolve()
    if isinstance(url, str) and url.endswith("/lma-bedrockkb-stack/template.yaml"):
        return REPO / "lma-bedrockkb-stack/template.yaml"
    return None


def _build(path: Path, logical_path: str, name_length: int, parent=None, passed=None) -> Stack:
    stack = Stack(path, logical_path, name_length, load(path), parent, passed or {})
    for logical_id, resource in (stack.template.get("Resources") or {}).items():
        if resource.get("Type") != NESTED_STACK_TYPE:
            continue
        source = _nested_source(stack, logical_id, resource)
        assert source is not None, f"{path.name}: no source known for nested stack {logical_id}"
        stack.children[logical_id] = _build(
            source,
            f"{logical_path}/{logical_id}",
            name_length + 1 + len(logical_id) + 1 + NESTED_SUFFIX,
            stack,
            (resource.get("Properties") or {}).get("Parameters") or {},
        )
    return stack


@pytest.fixture(scope="module")
def deployment() -> Stack:
    return _build(MAIN, "lma-main", _root_max_length())


def _stacks(stack: Stack):
    yield stack
    for child in stack.children.values():
        yield from _stacks(child)


def _parameter_length(stack: Stack, name: str) -> int:
    if name in stack.passed:
        return longest(stack.passed[name], stack.parent)
    declared = (stack.template.get("Parameters") or {}).get(name)
    if declared is None:
        raise Unbounded(f"{name} is not a parameter of {stack.path.name}")
    if stack.parent is None:
        if "MaxLength" in declared:
            return int(declared["MaxLength"])
        if "AllowedValues" in declared:
            return max(len(str(value)) for value in declared["AllowedValues"])
        raise Unbounded(f"deployer-supplied parameter {name}", deployer_supplied=True)
    if "Default" in declared:
        return len(str(declared["Default"]))
    raise Unbounded(f"{name} is neither passed nor defaulted")


def _variable_length(stack: Stack, variable: str, local: dict) -> int:
    if variable in local:
        return longest(local[variable], stack)
    if variable == "AWS::StackName":
        return stack.name_length
    if variable in PSEUDO_PARAMETERS:
        return PSEUDO_PARAMETERS[variable]
    if "." in variable:
        resource, attribute = variable.split(".", 1)
        return _getatt_length(stack, resource, attribute)
    if variable in (stack.template.get("Parameters") or {}):
        return _parameter_length(stack, variable)
    raise Unbounded(f"${{{variable}}}")


#: Custom resources whose output a name is built from: the type, the attribute,
#: and the most characters the function adds to the `InputString` it is given.
#: lma-cognito-stack's GetDomain lowercases its input and appends `-` and
#: `time.time_ns()`, 19 digits until the year 2286. A fixed length is the whole
#: output: lma-bedrockkb-stack's GetS3VectorBucketName returns `lma-s3v-` and 12
#: hexadecimal digits whatever its input.
CUSTOM_RESOURCE_OUTPUTS = {
    ("Custom::GetDomain", "OutputString"): 1 + 19,
    ("Custom::GetS3VectorBucketName", "BucketName"): ("fixed", len("lma-s3v-") + 12),
}


def _getatt_length(stack: Stack, resource: str, attribute: str) -> int:
    declared = (stack.template.get("Resources") or {}).get(resource) or {}
    added = CUSTOM_RESOURCE_OUTPUTS.get((declared.get("Type"), attribute))
    if isinstance(added, tuple):
        return added[1]
    if added is not None:
        return longest(declared["Properties"]["InputString"], stack) + added
    if resource in stack.children and attribute.startswith("Outputs."):
        child = stack.children[resource]
        output = (child.template.get("Outputs") or {}).get(attribute[len("Outputs.") :])
        if output is None:
            raise Unbounded(f"{resource}.{attribute}")
        return longest(output["Value"], child)
    raise Unbounded(f"{resource}.{attribute}")


def longest(node, stack: Stack) -> int:
    """The longest string `node` can evaluate to in `stack`."""
    if isinstance(node, (str, int, float, bool)):
        return len(str(node))
    if not isinstance(node, dict) or len(node) != 1:
        raise Unbounded(repr(node))
    ((function, argument),) = node.items()
    if function == "Ref":
        return _variable_length(stack, argument, {})
    if function == "Fn::Sub":
        body, local = (argument[0], argument[1]) if isinstance(argument, list) else (argument, {})
        literal = re.sub(r"\$\{!", "${", re.sub(r"\$\{[^!}][^}]*\}", "", body))
        return len(literal) + sum(
            _variable_length(stack, variable, local)
            for variable in re.findall(r"\$\{([^!}][^}]*)\}", body)
        )
    if function == "Fn::Join":
        separator, values = argument
        if not isinstance(values, list):
            raise Unbounded(repr(node))
        return len(separator) * max(len(values) - 1, 0) + sum(longest(v, stack) for v in values)
    if function == "Fn::If":
        # A branch that is only a deployer's own value does not bound the name;
        # the other branch, which a template builds, still has to fit.
        lengths, deployer_only = [], None
        for branch in argument[1:]:
            try:
                lengths.append(longest(branch, stack))
            except Unbounded as error:
                if not error.deployer_supplied:
                    raise
                deployer_only = error
        if not lengths:
            raise deployer_only
        return max(lengths)
    if function == "Fn::GetAtt":
        resource, attribute = argument if isinstance(argument, list) else argument.split(".", 1)
        return _getatt_length(stack, resource, attribute)
    if function == "Fn::Select" and argument[1] == {"Fn::Split": ["/", {"Ref": "AWS::StackId"}]}:
        # arn:<partition>:cloudformation:<region>:<account>:stack/<name>/<uuid>
        parts = {1: stack.name_length, 2: STACK_ID_UUID}
        if int(argument[0]) not in parts:
            raise Unbounded(repr(node))
        return parts[int(argument[0])]
    if function == "Fn::FindInMap":
        mapping = (stack.template.get("Mappings") or {}).get(argument[0]) or {}
        values = [
            value
            for entries in mapping.values()
            for key, value in entries.items()
            if not isinstance(argument[2], str) or key == argument[2]
        ]
        if not values:
            raise Unbounded(repr(node))
        return max(longest(value, stack) for value in values)
    raise Unbounded(repr(node))


def _values_at(properties: dict, path: str):
    head, _, rest = path.partition(".")
    if head.endswith("[]"):
        items = properties.get(head[:-2])
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                yield from _values_at(item, rest) if rest else [item]
        return
    if head not in properties:
        return
    value = properties[head]
    if rest:
        if isinstance(value, dict):
            yield from _values_at(value, rest)
    else:
        yield value


def explicit_names(deployment: Stack):
    """(where, value node, stack, limit) for every explicit name of a limited property."""
    for stack in _stacks(deployment):
        for logical_id, resource in (stack.template.get("Resources") or {}).items():
            limits = NAME_LIMITS.get(resource.get("Type"), {})
            properties = resource.get("Properties") or {}
            for path, limit in limits.items():
                for value in _values_at(properties, path):
                    where = f"{stack.logical_path}/{logical_id}.{path}"
                    yield where, value, stack, limit


#: Explicit names built from a stack name whose longest value the walk cannot
#: tell, each with the reason it cannot exceed its limit.
UNBOUNDED_NAMES: dict[str, str] = {}


def test_the_root_stack_name_check_is_where_the_walk_starts():
    assert _root_max_length() == 25


def test_every_nested_stack_of_the_main_template_has_a_known_source():
    nested = {
        name
        for name, resource in load(MAIN)["Resources"].items()
        if resource.get("Type") == NESTED_STACK_TYPE
    }
    assert nested == set(MAIN_NESTED_SOURCES)
    for source in MAIN_NESTED_SOURCES.values():
        assert (REPO / source).is_file(), source


def test_every_explicit_name_fits_its_limit_for_the_longest_stack_name(deployment):
    too_long = []
    for where, value, stack, limit in explicit_names(deployment):
        try:
            length = longest(value, stack)
        except Unbounded:
            continue
        if length > limit:
            too_long.append(f"{where}: up to {length} characters, limit {limit}")
    assert not too_long, "\n".join(too_long)


def test_every_explicit_name_can_be_bounded(deployment):
    """A name the walk cannot bound is a name the test above does not check."""
    unbounded = []
    for where, value, stack, _limit in explicit_names(deployment):
        try:
            longest(value, stack)
        except Unbounded as error:
            if where not in UNBOUNDED_NAMES:
                unbounded.append(f"{where}: {error}")
    assert not unbounded, "\n".join(unbounded)


def test_unbounded_names_list_only_names_that_still_exist(deployment):
    present = {where for where, *_ in explicit_names(deployment)}
    assert set(UNBOUNDED_NAMES) <= present
