# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The GovCloud template transform (lma_sdk/_core/govcloud).

The engine's operations are tested on small templates; the rules are tested by
transforming the repository's own templates, which is also what the
``govcloud_templates`` CI step does before linting them for us-gov-west-1.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from lma_sdk._core.govcloud import cfn_yaml, rules
from lma_sdk._core.govcloud.engine import (
    TemplateEdit,
    TransformError,
    evaluate_condition,
)
from lma_sdk._core.govcloud.transform import (
    TreeResult,
    check_tree,
    referenced_names,
    source_loader,
    transform_template,
    transform_tree,
)

REPO = Path(__file__).resolve().parents[3]


# ──────────────────────────────────────────────────────────────
# Reading and writing YAML
# ──────────────────────────────────────────────────────────────


def test_short_and_long_forms_load_alike():
    short = cfn_yaml.loads(
        "A: !Ref B\nC: !GetAtt D.Arn\nE: !Sub '${F}'\nG: !If [H, !Ref I, !Ref AWS::NoValue]\n"
        "J: !GetAtt K.Outputs.L\n"
    )
    assert short == {
        "A": {"Ref": "B"},
        "C": {"Fn::GetAtt": ["D", "Arn"]},
        "E": {"Fn::Sub": "${F}"},
        "G": {"Fn::If": ["H", {"Ref": "I"}, {"Ref": "AWS::NoValue"}]},
        "J": {"Fn::GetAtt": ["K", "Outputs.L"]},
    }


def test_policy_versions_stay_strings_and_code_stays_a_block():
    template = cfn_yaml.loads("Version: 2012-10-17\nCode: |\n  import x\n  print(x)\n")
    assert template["Version"] == "2012-10-17"
    text = cfn_yaml.dumps(template)
    assert "Code: |" in text
    assert cfn_yaml.loads(text) == template


def test_every_source_template_round_trips():
    for relative in rules.SOURCE_PATHS.values():
        template = cfn_yaml.load(str(REPO / relative))
        assert cfn_yaml.loads(cfn_yaml.dumps(template)) == template, relative


# ──────────────────────────────────────────────────────────────
# Static conditions
# ──────────────────────────────────────────────────────────────


def _template(**sections):
    return {"Resources": {}, **sections}


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ({"Fn::Equals": [{"Ref": "AWS::Region"}, "us-east-1"]}, False),
        ({"Fn::Equals": ["us-west-2", {"Ref": "AWS::Region"}]}, False),
        ({"Fn::Equals": [{"Ref": "AWS::Region"}, "us-gov-west-1"]}, None),
        ({"Fn::Equals": [{"Ref": "AWS::Partition"}, "aws-us-gov"]}, True),
        ({"Fn::Equals": [{"Ref": "Mode"}, "MICROVM"]}, False),
        ({"Fn::Equals": [{"Ref": "Mode"}, "EC2"]}, None),
        ({"Fn::Not": [{"Fn::Equals": [{"Ref": "Mode"}, "MICROVM"]}]}, True),
        ({"Fn::Equals": [{"Ref": "Pinned"}, "x"]}, True),
        (
            {
                "Fn::And": [
                    {"Fn::Equals": [{"Ref": "Pinned"}, "x"]},
                    {"Condition": "Unknown"},
                ]
            },
            None,
        ),
        (
            {
                "Fn::Or": [
                    {"Fn::Equals": [{"Ref": "Pinned"}, "x"]},
                    {"Condition": "Unknown"},
                ]
            },
            True,
        ),
        ({"Fn::Equals": [{"Ref": "Free"}, ""]}, None),
    ],
)
def test_evaluate_condition(condition, expected):
    template = _template(
        Parameters={
            "Mode": {"Type": "String", "AllowedValues": ["EC2", "FARGATE"]},
            "Pinned": {"Type": "String", "AllowedValues": ["x"]},
            "Free": {"Type": "String"},
        }
    )
    assert evaluate_condition(condition, template, {}, {}) is expected


def test_static_conditions_remove_collapse_and_cascade():
    edit = TemplateEdit(
        "t",
        {
            "Parameters": {
                "Engine": {
                    "Type": "String",
                    "AllowedValues": ["a", "b"],
                    "Default": "a",
                }
            },
            "Conditions": {
                "IsCommercialRegion": {
                    "Fn::Equals": [{"Ref": "AWS::Region"}, "us-east-1"]
                },
                "UseEngine": {
                    "Fn::And": [
                        {"Fn::Equals": [{"Ref": "Engine"}, "a"]},
                        {"Condition": "IsCommercialRegion"},
                    ]
                },
                "Other": {"Fn::Equals": [{"Ref": "Engine"}, "a"]},
            },
            "Resources": {
                "Gone": {"Type": "AWS::SNS::Topic", "Condition": "UseEngine"},
                "Kept": {
                    "Type": "AWS::SNS::Topic",
                    "Properties": {
                        "TopicName": {
                            "Fn::If": ["UseEngine", {"Ref": "Gone"}, "plain"]
                        },
                        "Tags": [
                            {
                                "Fn::If": [
                                    "UseEngine",
                                    {"Key": "k", "Value": "v"},
                                    {"Ref": "AWS::NoValue"},
                                ]
                            }
                        ],
                    },
                },
                "StillConditional": {"Type": "AWS::SNS::Topic", "Condition": "Other"},
            },
            "Outputs": {
                "GoneOut": {"Condition": "UseEngine", "Value": {"Ref": "Gone"}}
            },
        },
    )
    edit.apply_static_conditions()
    assert "Gone" not in edit.resources
    assert edit.resources["Kept"]["Properties"] == {"TopicName": "plain", "Tags": []}
    assert edit.resources["StillConditional"]["Condition"] == "Other"
    assert set(edit.conditions) == {"Other"}
    assert "GoneOut" not in edit.outputs
    assert edit.validate((), ()) == []


# ──────────────────────────────────────────────────────────────
# Removing resources
# ──────────────────────────────────────────────────────────────


def _role(statements, name="P"):
    return {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "Policies": [
                {"PolicyName": name, "PolicyDocument": {"Statement": statements}}
            ]
        },
    }


def test_removal_prunes_what_only_served_the_resource():
    edit = TemplateEdit(
        "t",
        {
            "Resources": {
                "Fn": {"Type": "AWS::Lambda::Function"},
                "FnPermission": {
                    "Type": "AWS::Lambda::Permission",
                    "Properties": {"FunctionName": {"Fn::GetAtt": ["Fn", "Arn"]}},
                },
                "Other": {"Type": "AWS::SNS::Topic"},
                "Caller": _role(
                    [
                        {
                            "Effect": "Allow",
                            "Action": "lambda:InvokeFunction",
                            "Resource": {"Fn::GetAtt": ["Fn", "Arn"]},
                        },
                        {
                            "Effect": "Allow",
                            "Action": "sns:Publish",
                            "Resource": [{"Ref": "Other"}, {"Ref": "Fn"}],
                        },
                    ]
                ),
                "OnlyFn": _role(
                    [{"Effect": "Allow", "Action": "x:Y", "Resource": {"Ref": "Fn"}}]
                ),
                "Waiter": {"Type": "AWS::SNS::Topic", "DependsOn": ["Fn", "Other"]},
                "Conditional": {
                    "Type": "AWS::IAM::Role",
                    "Properties": {
                        "Policies": [
                            {
                                "Fn::If": [
                                    "C",
                                    {
                                        "PolicyName": "Q",
                                        "PolicyDocument": {
                                            "Statement": [
                                                {
                                                    "Effect": "Allow",
                                                    "Action": "x:Y",
                                                    "Resource": {"Ref": "Fn"},
                                                }
                                            ]
                                        },
                                    },
                                    {"Ref": "AWS::NoValue"},
                                ]
                            }
                        ]
                    },
                },
            },
            "Conditions": {"C": {"Fn::Equals": [{"Ref": "AWS::AccountId"}, "1"]}},
            "Outputs": {
                "FnArn": {"Value": {"Fn::GetAtt": ["Fn", "Arn"]}},
                "OtherOut": {"Value": {"Ref": "Other"}},
            },
        },
    )
    edit.remove_resources(["Fn"], "test")
    assert "FnPermission" not in edit.resources
    caller = edit.resources["Caller"]["Properties"]["Policies"][0]["PolicyDocument"][
        "Statement"
    ]
    assert caller == [
        {"Effect": "Allow", "Action": "sns:Publish", "Resource": [{"Ref": "Other"}]}
    ]
    assert "Policies" not in edit.resources["OnlyFn"]["Properties"]
    assert edit.resources["Waiter"]["DependsOn"] == "Other"
    assert "Policies" not in edit.resources["Conditional"]["Properties"]
    assert set(edit.outputs) == {"OtherOut"}
    removals = {
        (r.resource, r.removed, r.narrowed) for r in edit.report.policy_removals
    }
    assert ("Caller.P", 1, 1) in removals
    assert ("OnlyFn.P", 1, 0) in removals
    assert edit.validate((), ()) == []


def test_removing_an_unknown_resource_fails():
    edit = TemplateEdit("t", {"Resources": {}})
    with pytest.raises(TransformError, match="need the same change"):
        edit.remove_resources(["Missing"], "test")


# ──────────────────────────────────────────────────────────────
# Validation
# ──────────────────────────────────────────────────────────────


def test_validate_reports_denied_types_dangling_references_and_empty_statements():
    edit = TemplateEdit(
        "t",
        {
            "Resources": {
                "Image": {"Type": "AWS::Lambda::MicrovmImage"},
                "Connector": {"Type": "AWS::Lambda::NetworkConnector"},
                "Cdn": {"Type": "AWS::CloudFront::Distribution"},
                "Uses": {
                    "Type": "AWS::SNS::Topic",
                    "Condition": "Missing",
                    "DependsOn": "Ghost",
                    "Properties": {
                        "A": {"Fn::Sub": "${Ghost.Arn}-${AWS::Region}"},
                        "B": {"Fn::FindInMap": ["M", "a", "b"]},
                    },
                },
                "Empty": {
                    "Type": "AWS::IAM::ManagedPolicy",
                    "Properties": {"PolicyDocument": {"Statement": []}},
                },
            }
        },
    )
    issues = "\n".join(edit.validate(rules.DENIED_TYPES, rules.DENIED_PREFIXES))
    for expected in (
        "Image has type AWS::Lambda::MicrovmImage",
        "Connector has type AWS::Lambda::NetworkConnector",
        "Cdn has type AWS::CloudFront::Distribution",
        "refers to Ghost",
        "condition Missing",
        "depends on Ghost",
        "mapping M",
        "Empty has a policy with an empty Statement list",
    ):
        assert expected in issues


def test_sub_variables_of_the_sub_map_are_not_references():
    edit = TemplateEdit(
        "t",
        {
            "Resources": {
                "T": {
                    "Type": "AWS::SNS::Topic",
                    "Properties": {
                        "TopicName": {"Fn::Sub": ["${Name}-${!Literal}", {"Name": "x"}]}
                    },
                }
            }
        },
    )
    assert edit.validate((), ()) == []


def test_replace_getatt_rewrites_plain_and_sub_references():
    edit = TemplateEdit(
        "t",
        {
            "Resources": {
                "T": {
                    "Type": "AWS::SNS::Topic",
                    "Properties": {
                        "A": {"Fn::GetAtt": ["Cdn", "DomainName"]},
                        "B": {"Fn::Sub": "https://${Cdn.DomainName}/x"},
                    },
                }
            }
        },
    )
    assert edit.replace_getatt("Cdn", "DomainName", {"Ref": "Host"}) == 2
    props = edit.resources["T"]["Properties"]
    assert props["A"] == {"Ref": "Host"}
    assert props["B"] == {
        "Fn::Sub": [
            "https://${GovCdnDomainName}/x",
            {"GovCdnDomainName": {"Ref": "Host"}},
        ]
    }


# ──────────────────────────────────────────────────────────────
# The repository's templates
# ──────────────────────────────────────────────────────────────


@pytest.fixture(scope="module", name="tree")
def tree_fixture() -> TreeResult:
    return transform_tree(source_loader(str(REPO)), standalone=rules.STANDALONE_KINDS)


def _template_of(tree: TreeResult, kind: str):
    nodes = [n for n in tree.nodes.values() if n.kind == kind]
    assert len(nodes) == 1, kind
    return nodes[0]


def test_the_tree_holds_every_deployed_template_and_nothing_govcloud_lacks(tree):
    kinds = {n.kind for n in tree.nodes.values()}
    assert kinds == set(rules.SOURCE_PATHS) - rules.EXCLUDED_KINDS
    for node in tree.nodes.values():
        for name, body in node.template.get("Resources", {}).items():
            rtype = body.get("Type", "")
            assert rtype not in rules.DENIED_TYPES, (node.location, name)
            assert not rtype.startswith(rules.DENIED_PREFIXES), (node.location, name)
        assert node.template["Metadata"]["LmaGovCloud"] == {"Region": "us-gov-west-1"}


def test_no_cloudfront_microvm_or_edge_reference_survives(tree):
    for node in tree.nodes.values():
        text = json.dumps(node.template)
        for word in (
            "cloudfront:CreateInvalidation",
            "edgelambda",
            "AWS::Lambda::Microvm",
            "cloudfront.${AWS::URLSuffix}",
        ):
            assert word not in text, (node.location, word)
        # Parameter names (the extension stacks' WebAppCloudFrontDistribution) may
        # stay; nothing may refer to a removed resource.
        referenced = referenced_names(node.template)
        for name in (
            "WebAppCloudFrontDistribution",
            "EdgeAuthFunction",
            "S3VectorIndex",
            "WebSocketCloudFrontDistribution",
            "VPMicrovmImage",
        ):
            assert name not in referenced or name in node.template.get(
                "Parameters", {}
            ), (node.location, name)


def test_the_source_templates_are_not_modified(tree):
    for node in tree.nodes.values():
        assert node.original == cfn_yaml.load(str(REPO / node.location)), node.location


def test_main_template(tree):
    main = _template_of(tree, "main").template
    params = main["Parameters"]
    for name in (
        "TranscriberDomainName",
        "TranscriberCertificateArn",
        "VncDomainName",
        "VncCertificateArn",
    ):
        assert "Default" not in params[name], name
    assert params["PublicIngressCidr"]["Default"] == "0.0.0.0/0"
    for name in (
        "CloudFrontPriceClass",
        "CloudFrontAllowedGeos",
        "WebAppCustomDomainName",
    ):
        assert name not in params
    assert sorted(params["VPLaunchType"]["AllowedValues"]) == ["EC2", "FARGATE"]
    assert params["VPLaunchType"]["Default"] == "EC2"
    assert params["EnableMicrovmAsr"]["AllowedValues"] == ["false"]
    resources = main["Resources"]
    assert "ASRMICROVMSTACK" not in resources
    assert "WebAppOriginAccessControl" not in resources
    assert resources["ValidateParameters"]["Properties"]["BedrockModelIds"] == [
        "us-gov.anthropic.claude-sonnet-5-5",
        "us-gov.anthropic.claude-haiku-5-5",
        "us-gov.anthropic.claude-haiku-4-5-20251001-v1:0",
        "amazon.titan-embed-text-v2:0",
    ]
    assert main["Rules"]["GovCloudRegion"]["Assertions"][0]["Assert"] == {
        "Fn::Equals": [{"Ref": "AWS::Region"}, "us-gov-west-1"]
    }
    assert (
        "quicksight.amazonaws-us-gov.com" in params["MCPServerCallbackURLs"]["Default"]
    )
    assert {
        "TranscriberLoadBalancerDNSName",
        "VncLoadBalancerDNSName",
        "ApplicationCloudfrontEndpoint",
    } <= set(main["Outputs"])


def test_ai_stack_serves_the_web_ui_from_the_rest_api(tree):
    ai = _template_of(tree, "ai").template
    resources = ai["Resources"]
    for name in (
        "WebAppCloudFrontDistribution",
        "SecurityHeadersPolicy",
        "EdgeAuthFunction",
        "EdgeAuthDeployerFunction",
        "CloudFrontPrefixList",
        "VncOriginVerifyHeaderValueSecret",
    ):
        assert name not in resources
    api = resources["ApiStack"]["Properties"]["Parameters"]
    assert api["WebUIBucketName"] == {"Ref": "WebAppBucket"}
    csp = api["WebUIContentSecurityPolicy"]["Fn::Sub"][0]
    assert "wss://${TranscriberDomainName} wss://${VncDomainName}" in csp
    assert "cloudfront.net" not in csp and "lambda-microvm" not in csp
    endpoint = json.dumps(ai["Outputs"]["CloudfrontEndpoint"])
    assert "execute-api" in endpoint and "/prod" in endpoint
    listener = resources["VNCALBListener"]["Properties"]
    assert (listener["Port"], listener["Protocol"]) == (443, "HTTPS")
    assert listener["Certificates"] == [
        {"CertificateArn": {"Ref": "VncCertificateArn"}}
    ]
    rule = resources["VNCALBListenerRule"]["Properties"]["Conditions"]
    assert [c["Field"] for c in rule] == ["path-pattern"]
    ingress = resources["ALBSecurityGroup"]["Properties"]["SecurityGroupIngress"]
    assert ingress == [
        {
            "IpProtocol": "tcp",
            "FromPort": 443,
            "ToPort": 443,
            "CidrIp": {"Ref": "PublicIngressCidr"},
            "Description": "HTTPS from PublicIngressCidr",
        }
    ]
    runtime = resources["WebUIDeployment"]["Properties"]
    assert runtime["DistributionId"] == ""
    assert runtime["RuntimeConfig"]["VITE_CLOUDFRONT_DOMAIN"] == {
        "Fn::Sub": "https://${VncDomainName}/"
    }
    # Cognito's hosted UI on its FIPS endpoint.
    assert ".auth-fips.${AWS::Region}.amazoncognito.com" in json.dumps(ai)
    assert ".auth.${AWS::Region}.amazoncognito.com" not in json.dumps(ai)


def test_api_stack_adds_the_s3_proxy(tree):
    api = _template_of(tree, "ai_api").template
    resources = api["Resources"]
    root = resources["WebUIRootMethod"]["Properties"]
    assert root["AuthorizationType"] == "NONE"
    assert root["Integration"]["Uri"]["Fn::Sub"].endswith(
        ":s3:path/${WebUIBucketName}/index.html"
    )
    proxy = resources["WebUIProxyMethod"]["Properties"]["Integration"]
    assert proxy["RequestParameters"] == {
        "integration.request.path.proxy": "method.request.path.proxy"
    }
    # Errors carry a fixed body, not S3's error document.
    for response in proxy["IntegrationResponses"][1:]:
        assert response["ContentHandling"] == "CONVERT_TO_TEXT"
        assert all(
            not str(v).startswith("$input")
            for v in response["ResponseTemplates"].values()
        )
    policy = resources["WebUIProxyRole"]["Properties"]["Policies"][0]["PolicyDocument"][
        "Statement"
    ]
    assert policy == [
        {
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": {"Fn::Sub": "arn:${AWS::Partition}:s3:::${WebUIBucketName}/*"},
        }
    ]
    deployments = [
        n for n, b in resources.items() if b["Type"] == "AWS::ApiGateway::Deployment"
    ]
    assert len(deployments) == 2 and all("Gov" in n for n in deployments)
    for deployment in deployments:
        assert {"WebUIRootMethod", "WebUIProxyMethod"} <= set(
            resources[deployment]["DependsOn"]
        )
    stage = json.dumps(resources["RestApiStage"]["Properties"]["DeploymentId"])
    assert all(n in stage for n in deployments)
    realtime = _template_of(tree, "ai_realtime").template
    assert realtime["Resources"]["RestApi"]["Properties"]["BinaryMediaTypes"] == ["*/*"]


def test_transcriber_is_served_over_https_on_the_operators_name(tree):
    transcriber = _template_of(tree, "transcriber").template
    resources = transcriber["Resources"]
    assert "WebSocketCloudFrontDistribution" not in resources
    listener = resources["TranscribingWebsocketLoadBalancerListener"]["Properties"]
    assert (listener["Port"], listener["Protocol"]) == (443, "HTTPS")
    for rule in (
        "TranscribingWebsocketLoadBalancerListenerRule1",
        "TranscribingWebsocketLoadBalancerListenerRule2",
    ):
        conditions = resources[rule]["Properties"]["Conditions"]
        assert conditions[0] == {
            "Field": "host-header",
            "HostHeaderConfig": {"Values": [{"Ref": "TranscriberDomainName"}]},
        }
        assert all(c["Field"] != "http-header" for c in conditions)
    assert transcriber["Outputs"]["WebSocketEndpoint"]["Value"] == {
        "Fn::Sub": "wss://${TranscriberDomainName}/api/v1/ws"
    }


def test_virtual_participant_runs_on_ecs_and_checks_live_view_tokens(tree):
    vp = _template_of(tree, "vp").template
    assert sorted(vp["Parameters"]["VPLaunchType"]["AllowedValues"]) == [
        "EC2",
        "FARGATE",
    ]
    assert (
        "amazon_nova_sonic"
        not in vp["Parameters"]["VoiceAssistantProvider"]["AllowedValues"]
    )
    assert not [n for n in vp["Resources"] if n.startswith("VPMicrovm")]
    env = {
        v["Name"]: v["Value"]
        for c in vp["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"]
        for v in c.get("Environment", [])
    }
    assert (
        env["BEDROCK_DOM_RESOLVER_MODEL_ID"]
        == "us-gov.anthropic.claude-haiku-4-5-20251001-v1:0"
    )
    assert env["VNC_VIEWER_TOKEN_CHECK"] == "true"
    assert "VNC_TOKEN_SIGNING_SECRET_ARN" not in env


def _statements(role: dict) -> list:
    found = []
    for policy in role["Properties"].get("Policies", []):
        if isinstance(policy, dict) and "Fn::If" in policy:
            policy = policy["Fn::If"][1]
        if isinstance(policy, dict) and "PolicyDocument" in policy:
            found.extend(policy["PolicyDocument"]["Statement"])
    return found


def test_only_the_key_function_reads_the_live_view_signing_secret(tree):
    vp = _template_of(tree, "vp").template
    readers = []
    for name, body in vp["Resources"].items():
        if body.get("Type") != "AWS::IAM::Role":
            continue
        for statement in _statements(body):
            if '"VncTokenSigningSecretArn"' in json.dumps(statement.get("Resource")):
                readers.append(name)
    assert readers == ["VncViewerKeyFunctionRole"]
    task_role = json.dumps(vp["Resources"]["TaskRole"])
    assert "VncTokenSigningSecretArn" not in task_role
    function = vp["Resources"]["VncViewerKeyFunction"]["Properties"]
    assert function["Environment"]["Variables"]["SIGNING_SECRET_ARN"] == {
        "Ref": "VncTokenSigningSecretArn"
    }


def test_each_launch_path_passes_the_participants_viewer_key(tree):
    vp = _template_of(tree, "vp").template
    resources = vp["Resources"]
    variables = resources["LMAVirtualParticipantSchedulerStateMachine"]["Properties"][
        "DefinitionString"
    ]["Fn::Sub"][1]
    states = json.dumps(variables["DispatchStates"])
    assert "DeriveVncViewerKey" in states and "NoVncViewerKey" in states
    assert "VncViewerKeyFunction.Arn" in states
    assert "VNC_VIEWER_KEY" in states and "$.vncViewerKey.key" in states
    assert "DeriveVncViewerKey" in json.dumps(variables["DispatchStateName"])
    invoke = {"Fn::GetAtt": ["VncViewerKeyFunction", "Arn"]}
    for role in (
        "LMAVirtualParticipantSchedulerStateMachineRole",
        "VirtualParticipantSchedulerRole",
    ):
        assert any(
            st.get("Action") == "lambda:InvokeFunction" and st.get("Resource") == invoke
            for st in _statements(resources[role])
        ), role
    scheduler = resources["VirtualParticipantSchedulerFunction"]["Properties"]
    assert (
        scheduler["Environment"]["Variables"]["VNC_VIEWER_KEY_FUNCTION_ARN"] == invoke
    )


def test_the_ecs_dispatch_states_parse_as_json_after_the_insert(tree):
    vp = _template_of(tree, "vp").template
    variables = vp["Resources"]["LMAVirtualParticipantSchedulerStateMachine"][
        "Properties"
    ]["DefinitionString"]["Fn::Sub"][1]
    states = variables["DispatchStates"]
    text = states["Fn::If"][2]["Fn::Sub"] if "Fn::If" in states else states["Fn::Sub"]
    parsed = json.loads("{" + text.rstrip().rstrip(",") + "}")
    assert parsed["DeriveVncViewerKey"]["Next"] == "RunTask"
    assert parsed["DeriveVncViewerKey"]["Catch"][0]["Next"] == "NoVncViewerKey"
    assert (
        "Lambda.TooManyRequestsException"
        in parsed["DeriveVncViewerKey"]["Retry"][0]["ErrorEquals"]
    )
    assert parsed["NoVncViewerKey"]["Next"] == "RunTask"
    environment = parsed["RunTask"]["Parameters"]["Overrides"]["ContainerOverrides"][0][
        "Environment"
    ]
    assert {"Name": "VNC_VIEWER_KEY", "Value.$": "$.vncViewerKey.key"} in environment


def test_the_minter_signs_with_participant_keys_in_govcloud(tree):
    resolvers = _template_of(tree, "ai_lambda_resolvers").template
    variables = resolvers["Resources"]["VncEdgeTokenFunction"]["Properties"][
        "Environment"
    ]["Variables"]
    assert variables["VIEWER_TOKEN_KEY_SCOPE"] == "participant"


def test_the_key_function_derives_the_key_the_minter_signs_with(monkeypatch):
    import importlib.util
    import sys
    import types

    from lma_sdk._core.govcloud import fragments

    class _Secrets:
        def get_secret_value(self, SecretId):
            assert SecretId == "arn:secret"
            return {"SecretString": "root-secret"}

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda service: _Secrets()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setenv("SIGNING_SECRET_ARN", "arn:secret")
    module = types.ModuleType("vnc_viewer_key")
    code = compile(fragments.VNC_VIEWER_KEY_FUNCTION_CODE, "vnc_viewer_key", "exec")
    exec(code, module.__dict__)  # noqa: S102  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected

    minter_path = REPO / "lma-ai-stack/source/lambda_functions/vnc_edge_token/index.py"
    monkeypatch.syspath_prepend(str(minter_path.parent))
    fake_boto3.client = lambda service, *a, **k: _Secrets()
    spec = importlib.util.spec_from_file_location("vnc_edge_token_index", minter_path)
    minter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(minter)

    key = module.handler({"virtualParticipantId": "vp-1"}, None)["key"]
    assert key == minter.participant_key("root-secret", "vp-1")
    assert key != module.handler({"virtualParticipantId": "vp-2"}, None)["key"]
    assert module.handler({}, None) == {"key": ""}
    assert module.handler({"virtualParticipantId": 7}, None) == {"key": ""}
    monkeypatch.setenv("SIGNING_SECRET_ARN", "")
    assert module.handler({"virtualParticipantId": "vp-1"}, None) == {"key": ""}


def test_knowledge_base_uses_opensearch_serverless(tree):
    kb = _template_of(tree, "kb").template
    resources = kb["Resources"]
    assert not [n for n in resources if n.startswith(("S3Vector", "GetS3Vector"))]
    storage = resources["KnowledgeBaseS3Vectors"]["Properties"]["StorageConfiguration"]
    assert storage["Type"] == "OPENSEARCH_SERVERLESS"
    assert storage["OpensearchServerlessConfiguration"]["CollectionArn"] == {
        "Fn::GetAtt": ["OSSCollection", "Arn"]
    }
    assert (
        resources["OSSIndex"]["Properties"]["IndexName"]
        == storage["OpensearchServerlessConfiguration"]["VectorIndexName"]
    )
    role = resources["KnowledgeBaseServiceRole"]["Properties"]["Policies"]
    assert any(
        p.get("PolicyName") == "opensearch-serverless-access"
        for p in role
        if isinstance(p, dict)
    )


def test_the_ui_bundle_option_points_the_deployment_at_the_govcloud_bundle():
    template = cfn_yaml.load(str(REPO / rules.SOURCE_PATHS["ai"]))
    edit = transform_template(
        "ai", template, rules.TransformOptions(ui_bundle="ui-0123456789abcdef.zip")
    )
    key = edit.resources["WebUIDeployment"]["Properties"]["AssetsKey"]
    assert key == {
        "Fn::Sub": "${BootstrapS3Prefix}/${BootstrapVersion}/ui-0123456789abcdef.zip"
    }


def test_a_rule_naming_a_resource_the_template_lacks_fails():
    template = cfn_yaml.load(str(REPO / rules.SOURCE_PATHS["transcriber"]))
    del template["Resources"]["CustomHeaderNameSecret"]
    with pytest.raises(TransformError, match="CustomHeaderNameSecret"):
        transform_template("transcriber", template, rules.TransformOptions())


def test_the_tree_check_reports_parameter_and_output_mismatches(tree):
    broken = copy.deepcopy(tree)
    main = next(n for n in broken.nodes.values() if n.kind == "main")
    main.template["Resources"]["AISTACK"]["Properties"]["Parameters"]["NotDeclared"] = (
        "x"
    )
    main.template["Outputs"]["Reads"] = {
        "Value": {"Fn::GetAtt": ["AISTACK", "Outputs.NoSuchOutput"]}
    }
    transcriber_params = main.template["Resources"]["WEBSOCKETTRANSCRIBERSTACK"][
        "Properties"
    ]["Parameters"]
    del transcriber_params["TranscriberCertificateArn"]
    issues = "\n".join(check_tree(broken))
    assert "passes AISTACK the parameter NotDeclared" in issues
    assert "reads AISTACK.Outputs.NoSuchOutput" in issues
    assert (
        "does not pass WEBSOCKETTRANSCRIBERSTACK its required parameter TranscriberCertificateArn"
        in issues
    )


def test_an_unknown_nested_stack_fails_the_transform():
    def loader(kind, parent, resource):
        if kind == "main":
            template = cfn_yaml.load(str(REPO / rules.SOURCE_PATHS["main"]))
            template["Resources"]["NEWSTACK"] = {
                "Type": "AWS::CloudFormation::Stack",
                "Properties": {"TemplateURL": "https://x"},
            }
            return "main", template
        return source_loader(str(REPO))(kind, parent, resource)

    with pytest.raises(TransformError, match="NEWSTACK is not in the GovCloud rules"):
        transform_tree(loader)


def test_a_deny_statement_naming_a_removed_resource_fails_the_transform():
    edit = TemplateEdit(
        "t",
        {
            "Resources": {
                "Fn": {"Type": "AWS::Lambda::Function"},
                "Role": _role(
                    [{"Effect": "Deny", "Action": "x:Y", "Resource": {"Ref": "Fn"}}]
                ),
            }
        },
    )
    with pytest.raises(TransformError, match="Deny statement"):
        edit.remove_resources(["Fn"], "test")
