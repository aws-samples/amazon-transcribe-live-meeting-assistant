# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""What the GovCloud transform changes in each LMA template.

Each template has a *kind*. :data:`CHILD_KINDS` says which nested stack
resource holds which kind, so a template is recognised by its place in the
stack tree, in the source tree and among the packaged copies a publish
uploads alike. :data:`RULES` maps a kind to its function; :func:`common`
runs after it on every template.

A rule names the logical ids it removes or rewrites, and fails (with
:class:`.engine.TransformError`) when one is missing, so a template change that
the rules do not know about stops the publish instead of producing a template
with something left in it. ``docs/govcloud-deployment.md`` describes the result
for an operator; keep the two in step.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from lma_sdk._core.govcloud import fragments
from lma_sdk._core.govcloud.engine import TemplateEdit, TransformError

#: The one GovCloud Region LMA supports (us-gov-east-1 lacks Amazon Translate,
#: Amazon Comprehend, Transcribe language identification and redaction, and
#: Bedrock AgentCore).
SUPPORTED_REGION = "us-gov-west-1"
#: Every AWS GovCloud (US) Region's name starts with this.
GOVCLOUD_REGION_PREFIX = "us-gov-"

#: Resource types GovCloud does not offer. cfn-lint (the lint gate) knows the
#: CloudFront and S3 Vectors types are absent in us-gov-west-1, but has no
#: schema at all for the Lambda MicroVM types, so it would pass them silently.
DENIED_TYPES = frozenset(
    {
        "AWS::Lambda::MicrovmImage",
        "AWS::Lambda::NetworkConnector",
        "AWS::Lambda::Url",
        "Custom::EdgeAuthFunction",
        "Custom::CloudFrontPrefixList",
        "Custom::MicrovmImageVersionPruner",
        "Custom::GetS3VectorBucketName",
    }
)
DENIED_PREFIXES = ("AWS::CloudFront::", "AWS::S3Vectors::")

#: The Amazon Bedrock models the GovCloud templates default to, each listed for
#: us-gov-west-1 in the Amazon Bedrock model table (cross-Region inference
#: through the ``us-gov.`` geography; Titan Text Embeddings V2 in-Region).
GOVCLOUD_MODELS = {
    "global.anthropic.claude-sonnet-5-5": "us-gov.anthropic.claude-sonnet-5-5",
    "global.anthropic.claude-haiku-5-5": "us-gov.anthropic.claude-haiku-5-5",
    "global.anthropic.claude-haiku-4-5-20251001-v1:0": "us-gov.anthropic.claude-haiku-4-5-20251001-v1:0",
}

#: The REST API stage the web UI is served from.
API_STAGE = "prod"

#: Amazon Quick's OAuth callback in AWS GovCloud (US-West), replacing the
#: commercial Regions' callbacks in MCPServerCallbackURLs' default.
GOVCLOUD_MCP_CALLBACK_URLS = (
    "https://us-gov-west-1.quicksight.amazonaws-us-gov.com/sn/oauthcallback,"
    "http://localhost:3000/callback"
)

#: The ALB listeners' TLS policy: TLS 1.3 and 1.2, with FIPS-validated
#: cryptography on the load balancer.
ALB_SSL_POLICY = "ELBSecurityPolicy-TLS13-1-2-FIPS-2023-04"

#: Which nested stack resource holds which kind of template.
CHILD_KINDS: Dict[Tuple[str, str], str] = {
    ("main", "LLMTEMPLATESTACK"): "llm_template",
    ("main", "CHATBUTTONCONFIGSTACK"): "chat_button",
    ("main", "NOVASONICONFIGSTACK"): "nova_sonic_config",
    ("main", "COGNITOSTACK"): "cognito",
    ("main", "AISTACK"): "ai",
    ("main", "BEDROCKKB"): "kb",
    ("main", "TRANSCRIPTBEDROCKKB"): "kb",
    ("main", "MEETINGASSISTSETUP"): "meetingassist",
    ("main", "VPCSTACK"): "vpc",
    ("main", "ASRMICROVMSTACK"): "asr",
    ("main", "WEBSOCKETTRANSCRIBERSTACK"): "transcriber",
    ("main", "VIRTUALPARTICIPANTSTACK"): "vp",
    ("main", "BROWSEREXTENSIONSTACK"): "browser_extension",
    ("main", "DESKTOPCAPTUREAPPSTACK"): "desktop_capture",
    ("ai", "LambdaImagesStack"): "ai_lambda_images",
    ("ai", "LambdaResolversStack"): "ai_lambda_resolvers",
    ("ai", "RealtimeStack"): "ai_realtime",
    ("ai", "ApiStack"): "ai_api",
    ("ai", "MeetingEventsStack"): "ai_meeting_events",
    ("ai", "AwsContextStack"): "ai_aws_context",
}

#: The source file of each kind, relative to the repository root.
SOURCE_PATHS: Dict[str, str] = {
    "main": "lma-main.yaml",
    "llm_template": "lma-llm-template-setup-stack/deployment/llm-template-setup.yaml",
    "chat_button": "lma-chat-button-config-stack/deployment/chat-button-config.yaml",
    "nova_sonic_config": "lma-nova-sonic-config-stack/deployment/nova-sonic-config.yaml",
    "cognito": "lma-cognito-stack/deployment/lma-cognito-stack.yaml",
    "ai": "lma-ai-stack/deployment/lma-ai-stack.yaml",
    "ai_lambda_images": "lma-ai-stack/deployment/lma-ai-lambda-images.yaml",
    "ai_lambda_resolvers": "lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml",
    "ai_realtime": "lma-ai-stack/deployment/lma-ai-realtime.yaml",
    "ai_api": "lma-ai-stack/deployment/lma-ai-api.yaml",
    "ai_meeting_events": "lma-ai-stack/deployment/lma-ai-meeting-events.yaml",
    "ai_aws_context": "lma-ai-stack/deployment/lma-ai-aws-context.yaml",
    "kb": "lma-bedrockkb-stack/template.yaml",
    "meetingassist": "lma-meetingassist-setup-stack/template.yaml",
    "vpc": "lma-vpc-stack/template.yaml",
    "asr": "lma-asr-microvm-stack/template.yaml",
    "transcriber": "lma-websocket-transcriber-stack/deployment/lma-websocket-transcriber.yaml",
    "vp": "lma-virtual-participant-stack/template.yaml",
    "browser_extension": "lma-browser-extension-stack/template.yaml",
    "desktop_capture": "lma-desktop-capture-app-stack/template.yaml",
    "bedrockagent": "lma-bedrockagent-stack/template.yaml",
}

#: Templates transformed on their own, not as a nested stack of lma-main.yaml.
STANDALONE_KINDS = ("bedrockagent",)


@dataclass
class TransformOptions:
    """Values the transform takes from the publish.

    ``ui_bundle`` is the file name of the web UI zip built for the REST API's
    stage path (``make ui-bundle UI_BASE=/prod/``); ``None`` leaves the AI
    stack's AssetsKey as it is (a transform of the source templates in CI).
    """

    ui_bundle: Optional[str] = None
    notes: List[str] = field(default_factory=list)


Rule = Callable[[TemplateEdit, TransformOptions], None]


# ──────────────────────────────────────────────────────────────
# Shared parameters
# ──────────────────────────────────────────────────────────────

_GROUP = "AWS GovCloud (US) endpoints"

_HOSTNAME_PATTERN = r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
_CERTIFICATE_PATTERN = (
    r"^arn:aws-us-gov:acm:[a-z0-9-]+:[0-9]{12}:certificate/[A-Za-z0-9-]+$"
)
_CIDR_PATTERN = r"^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$"

GOVCLOUD_PARAMETERS: Dict[str, Dict[str, Any]] = {
    "TranscriberDomainName": {
        "Type": "String",
        "AllowedPattern": _HOSTNAME_PATTERN,
        "ConstraintDescription": "Must be a lowercase DNS name, such as transcriber.example.gov.",
        "Description": (
            "The DNS name the WebSocket transcriber is reached on (browser extension, Stream "
            "Audio, desktop capture app). After the deployment, create a DNS record (CNAME or "
            "alias) for it pointing at the TranscriberLoadBalancerDNSName output. "
            "TranscriberCertificateArn must cover it."
        ),
    },
    "TranscriberCertificateArn": {
        "Type": "String",
        "AllowedPattern": _CERTIFICATE_PATTERN,
        "ConstraintDescription": "Must be the ARN of an AWS Certificate Manager certificate.",
        "Description": (
            "ARN of an AWS Certificate Manager certificate in this Region for "
            "TranscriberDomainName. The transcriber's load balancer serves HTTPS with it."
        ),
    },
    "VncDomainName": {
        "Type": "String",
        "AllowedPattern": _HOSTNAME_PATTERN,
        "ConstraintDescription": "Must be a lowercase DNS name, such as live-view.example.gov.",
        "Description": (
            "The DNS name the Virtual Participant live view is reached on. After the "
            "deployment, create a DNS record (CNAME or alias) for it pointing at the "
            "VncLoadBalancerDNSName output. VncCertificateArn must cover it."
        ),
    },
    "VncCertificateArn": {
        "Type": "String",
        "AllowedPattern": _CERTIFICATE_PATTERN,
        "ConstraintDescription": "Must be the ARN of an AWS Certificate Manager certificate.",
        "Description": (
            "ARN of an AWS Certificate Manager certificate in this Region for VncDomainName. "
            "One certificate may cover both names."
        ),
    },
    "PublicIngressCidr": {
        "Type": "String",
        "Default": "0.0.0.0/0",
        "AllowedPattern": _CIDR_PATTERN,
        "ConstraintDescription": "Must be an IPv4 CIDR block, such as 203.0.113.0/24.",
        "Description": (
            "The IPv4 range the transcriber's and the live view's load balancers accept HTTPS "
            "connections from. Narrow it to your organisation's egress range where every user "
            "connects from there."
        ),
    },
}

_LABELS = {
    "TranscriberDomainName": "Transcriber DNS name",
    "TranscriberCertificateArn": "Transcriber certificate ARN",
    "VncDomainName": "Virtual Participant live view DNS name",
    "VncCertificateArn": "Virtual Participant live view certificate ARN",
    "PublicIngressCidr": "Load balancer ingress CIDR",
}


def _add_govcloud_parameters(
    edit: TemplateEdit, names: List[str], *, nested: bool
) -> None:
    for name in names:
        body = copy.deepcopy(GOVCLOUD_PARAMETERS[name])
        if nested:
            body = {"Type": "String", "Description": body["Description"]}
            if name == "PublicIngressCidr":
                body["Default"] = "0.0.0.0/0"
        edit.add_parameter(
            name,
            body,
            group=None if nested else _GROUP,
            label=None if nested else _LABELS[name],
        )


def _stack_parameters(edit: TemplateEdit, resource: str) -> Dict[str, Any]:
    return edit.properties(resource).setdefault("Parameters", {})


def _drop_stack_parameters(edit: TemplateEdit, resource: str, names: List[str]) -> None:
    passed = _stack_parameters(edit, resource)
    for name in names:
        if name not in passed:
            raise TransformError(f"{edit.name}: {resource} is not passed {name}")
        del passed[name]


def _is_cloudfront_statement(statement: Dict[str, Any]) -> bool:
    """A statement about CloudFront: its actions, or its service principal."""
    actions = statement.get("Action")
    actions = actions if isinstance(actions, list) else [actions]
    if actions and all(
        isinstance(a, str) and a.startswith("cloudfront:") for a in actions
    ):
        return True
    principal = statement.get("Principal")
    if isinstance(principal, dict):
        service = principal.get("Service")
        services = service if isinstance(service, list) else [service]
        return any("cloudfront." in str(s) for s in services)
    return False


_VP_LAUNCH_TYPE_DESCRIPTION = (
    "Compute platform for Virtual Participant containers: EC2 (the default; an ECS "
    "cluster with a warm-instance capacity provider and image caching) or FARGATE "
    "(serverless ECS tasks with SOCI lazy loading). The MICROVM launch type of the "
    "commercial Regions is not offered in AWS GovCloud (US)."
)


def _restrict_vp_launch_type(edit: TemplateEdit) -> None:
    edit.restrict_parameter(
        "VPLaunchType",
        drop=["MICROVM"],
        default="EC2",
        reason="Lambda MicroVMs are not offered",
    )
    edit.parameters["VPLaunchType"]["Description"] = _VP_LAUNCH_TYPE_DESCRIPTION


# ──────────────────────────────────────────────────────────────
# lma-main.yaml
# ──────────────────────────────────────────────────────────────


def main(edit: TemplateEdit, options: TransformOptions) -> None:
    _add_govcloud_parameters(edit, list(GOVCLOUD_PARAMETERS), nested=False)

    # The deployment refuses a Region other than us-gov-west-1 before it creates
    # anything.
    edit.section("Rules")["GovCloudRegion"] = {
        "Assertions": [
            {
                "Assert": {"Fn::Equals": [{"Ref": "AWS::Region"}, SUPPORTED_REGION]},
                "AssertDescription": (
                    f"This template deploys in {SUPPORTED_REGION} only. us-gov-east-1 does not "
                    "offer Amazon Translate, Amazon Comprehend or Amazon Bedrock AgentCore, which "
                    "LMA uses."
                ),
            }
        ]
    }

    # Lambda MicroVMs are not offered in GovCloud: no ASR engine, no voice
    # enrollment (it needs the ASR engine), and the Virtual Participant runs on
    # EC2 or Fargate. AWS Context is offered in commercial Regions only.
    edit.pin_parameter("EnableMicrovmAsr", "false", "Lambda MicroVMs are not offered")
    edit.pin_parameter("EnableVoiceEnrollment", "false", "needs the ASR MicroVM engine")
    edit.pin_parameter("EnableAwsContext", "false", "not offered in GovCloud")
    _restrict_vp_launch_type(edit)
    edit.set_parameter_default(
        "MCPServerCallbackURLs",
        GOVCLOUD_MCP_CALLBACK_URLS,
        "Amazon Quick in AWS GovCloud (US-West)",
    )

    # The CloudFront distribution's settings and its custom domain (whose
    # certificate had to be in us-east-1).
    cloudfront_parameters = [
        "CloudFrontPriceClass",
        "CloudFrontAllowedGeos",
        "WebAppCustomDomainName",
        "WebAppCustomDomainCertificateArn",
    ]
    _drop_stack_parameters(
        edit, "AISTACK", cloudfront_parameters + ["WebAppOriginAccessControlId"]
    )
    _drop_stack_parameters(edit, "WEBSOCKETTRANSCRIBERSTACK", ["CloudFrontPriceClass"])
    edit.remove_resources(["WebAppOriginAccessControl"], "CloudFront is not offered")
    edit.remove_parameters(cloudfront_parameters, "CloudFront is not offered")

    ai = _stack_parameters(edit, "AISTACK")
    for name in (
        "TranscriberDomainName",
        "VncDomainName",
        "VncCertificateArn",
        "PublicIngressCidr",
    ):
        ai[name] = {"Ref": name}
    transcriber = _stack_parameters(edit, "WEBSOCKETTRANSCRIBERSTACK")
    for name in (
        "TranscriberDomainName",
        "TranscriberCertificateArn",
        "PublicIngressCidr",
    ):
        transcriber[name] = {"Ref": name}

    # The AI stack has no distribution id to give, and no origin-verify secret:
    # without CloudFront in front, the live view's load balancer checks the
    # viewer's token itself (in the Virtual Participant's task).
    for output in ("CloudFrontDistributionId", "VncOriginVerifyHeaderValueSecretArn"):
        if not edit.replace_getatt("AISTACK", f"Outputs.{output}", ""):
            raise TransformError(f"{edit.name}: nothing reads AISTACK.Outputs.{output}")
    vp = _stack_parameters(edit, "VIRTUALPARTICIPANTSTACK")
    # The Virtual Participant publishes its live view on wss://<this>/vnc/<id>.
    vp["CloudFrontDomainName"] = {"Ref": "VncDomainName"}
    vp["VncTokenSigningSecretArn"] = {
        "Fn::GetAtt": ["AISTACK", "Outputs.VncTokenSigningSecretArn"]
    }

    # The models every deployment calls, as ValidateParameters checks them.
    models = edit.properties("ValidateParameters").get("BedrockModelIds")
    if not isinstance(models, list):
        raise TransformError(
            f"{edit.name}: ValidateParameters has no BedrockModelIds list"
        )
    edit.properties("ValidateParameters")["BedrockModelIds"] = [
        GOVCLOUD_MODELS.get(m, m) for m in models
    ]
    edit.report.notes.append("ValidateParameters checks the us-gov. model ids")

    # Outputs: the web UI URL keeps its name (it now points at the REST API's
    # stage), the distribution's domain goes, the load balancers' DNS names
    # (for the operator's DNS records) are added.
    edit.remove_outputs(["WebAppCloudFrontDomainName"])
    edit.add_outputs(
        {
            "TranscriberLoadBalancerDNSName": {
                "Description": "Create the DNS record for TranscriberDomainName pointing at this name.",
                "Value": {
                    "Fn::GetAtt": [
                        "WEBSOCKETTRANSCRIBERSTACK",
                        "Outputs.TranscriberLoadBalancerDNSName",
                    ]
                },
            },
            "VncLoadBalancerDNSName": {
                "Description": "Create the DNS record for VncDomainName pointing at this name.",
                "Value": {"Fn::GetAtt": ["AISTACK", "Outputs.VncLoadBalancerDNSName"]},
            },
        }
    )
    output = edit.outputs.get("ApplicationCloudfrontEndpoint")
    if isinstance(output, dict):
        output["Description"] = (
            "The web UI's URL, on the REST API's prod stage (CloudFront is not offered in "
            "GovCloud)."
        )


# ──────────────────────────────────────────────────────────────
# lma-ai-stack.yaml
# ──────────────────────────────────────────────────────────────

_AI_REMOVED = [
    "WebAppCloudFrontDistribution",
    "SecurityHeadersPolicy",
    # Lambda@Edge: deployed into us-east-1, which a GovCloud account cannot reach,
    # to check the live view's token at CloudFront. The Virtual Participant's own
    # websockify checks it in GovCloud.
    "EdgeAuthFunction",
    "EdgeAuthFunctionRole",
    "EdgeAuthDeployerFunction",
    "EdgeAuthDeployerRole",
    "EdgeAuthDeployerLogGroup",
    # The CloudFront origin-facing prefix list is not offered in GovCloud.
    "CloudFrontPrefixList",
    "GetCloudFrontPrefixListFunction",
    "GetCloudFrontPrefixListFunctionLogGroup",
    "GetCloudFrontPrefixListRole",
    # Tied requests to this deployment's distribution.
    "VncOriginVerifyHeaderValueSecret",
]


def _api_host_parts() -> List[Any]:
    # Fn::Join rather than Fn::Sub: the value is placed in other Subs' variable
    # maps, where Fn::Join is among the functions CloudFormation accepts.
    return [
        {"Fn::GetAtt": ["RealtimeStack", "Outputs.RestApiId"]},
        ".execute-api.",
        {"Ref": "AWS::Region"},
        ".",
        {"Ref": "AWS::URLSuffix"},
    ]


def _web_ui_location() -> Dict[str, Any]:
    """``<rest-api-id>.execute-api.<region>.<suffix>/prod``: where the web UI is served."""
    return {"Fn::Join": ["", _api_host_parts() + [f"/{API_STAGE}"]]}


def _web_ui_origin() -> Dict[str, Any]:
    return {"Fn::Join": ["", ["https://"] + _api_host_parts()]}


def _govcloud_csp(edit: TemplateEdit) -> Dict[str, Any]:
    """The distribution's Content-Security-Policy, with the GovCloud hosts.

    ``connect-src`` names the transcriber's and the live view's own DNS names in
    place of ``*.cloudfront.net`` and the MicroVM endpoints, and Cognito's FIPS
    endpoint beside the standard one.
    """
    policy = edit.properties("SecurityHeadersPolicy")
    csp = (
        policy.get("ResponseHeadersPolicyConfig", {})
        .get("SecurityHeadersConfig", {})
        .get("ContentSecurityPolicy", {})
        .get("ContentSecurityPolicy")
    )
    if not (isinstance(csp, dict) and isinstance(csp.get("Fn::Sub"), list)):
        raise TransformError(
            f"{edit.name}: SecurityHeadersPolicy's CSP is not the Fn::Sub it was"
        )
    text, variables = csp["Fn::Sub"][0], dict(csp["Fn::Sub"][1])
    replacements = {
        "wss://*.cloudfront.net wss://*.lambda-microvm.${AWS::Region}.on.aws": "wss://${TranscriberDomainName} wss://${VncDomainName}",
        "https://cognito-idp.${AWS::Region}.${AWS::URLSuffix}": "https://cognito-idp.${AWS::Region}.${AWS::URLSuffix} "
        "https://cognito-idp-fips.${AWS::Region}.${AWS::URLSuffix}",
    }
    for old, new in replacements.items():
        if old not in text:
            raise TransformError(f"{edit.name}: the CSP no longer contains {old!r}")
        text = text.replace(old, new)
    return {"Fn::Sub": [text, variables]}


def ai(edit: TemplateEdit, options: TransformOptions) -> None:
    edit.pin_parameter("WebAppCustomDomainName", "", "CloudFront is not offered")
    edit.pin_parameter(
        "WebAppCustomDomainCertificateArn", "", "CloudFront is not offered"
    )
    edit.pin_parameter("CloudFrontAllowedGeos", "", "CloudFront is not offered")
    edit.pin_parameter("EnableVoiceEnrollment", "false", "needs the ASR MicroVM engine")
    edit.pin_parameter("EnableAwsContext", "false", "not offered in GovCloud")
    _restrict_vp_launch_type(edit)
    _add_govcloud_parameters(
        edit,
        [
            "TranscriberDomainName",
            "VncDomainName",
            "VncCertificateArn",
            "PublicIngressCidr",
        ],
        nested=True,
    )
    # Resolve the custom domain conditions before rewriting what they choose between.
    edit.apply_static_conditions()

    csp = _govcloud_csp(edit)

    # The web UI is served from the REST API's prod stage. The API's CORS origin
    # is the bare origin; every other use is a URL under the stage path.
    api = _stack_parameters(edit, "ApiStack")
    api["AllowedOrigins"] = _web_ui_origin()
    api["WebUIBucketName"] = {"Ref": "WebAppBucket"}
    api["WebUIContentSecurityPolicy"] = csp
    api["WebUIFrameOptions"] = {"Fn::If": ["ShouldAllowEmbedOrigins", "", "DENY"]}
    if not edit.replace_getatt(
        "WebAppCloudFrontDistribution", "DomainName", _web_ui_location()
    ):
        raise TransformError(
            f"{edit.name}: nothing reads WebAppCloudFrontDistribution.DomainName"
        )
    deployment = edit.properties("WebUIDeployment")
    deployment["DistributionId"] = ""
    runtime = deployment.get("RuntimeConfig") or {}
    # The web UI builds the live view's address from this host.
    runtime["VITE_CLOUDFRONT_DOMAIN"] = {"Fn::Sub": "https://${VncDomainName}/"}
    if options.ui_bundle:
        key = deployment.get("AssetsKey")
        text = key.get("Fn::Sub") if isinstance(key, dict) else None
        if not isinstance(text, str) or not re.search(r"ui-[^/]*\.zip$", text):
            raise TransformError(
                f"{edit.name}: WebUIDeployment's AssetsKey is not the UI zip it was"
            )
        deployment["AssetsKey"] = {
            "Fn::Sub": re.sub(r"ui-[^/]*\.zip$", options.ui_bundle, text)
        }
        edit.report.notes.append(
            f"web UI bundle built for /{API_STAGE}/: {options.ui_bundle}"
        )

    # The live view's load balancer: HTTPS on the operator's DNS name and
    # certificate, from PublicIngressCidr, with no origin-verify header (nothing
    # in front of it adds one).
    sg = edit.properties("ALBSecurityGroup")
    sg["GroupDescription"] = (
        "Security group for the Virtual Participant live view load balancer"
    )
    sg["SecurityGroupIngress"] = [
        {
            "IpProtocol": "tcp",
            "FromPort": 443,
            "ToPort": 443,
            "CidrIp": {"Ref": "PublicIngressCidr"},
            "Description": "HTTPS from PublicIngressCidr",
        }
    ]
    listener = edit.properties("VNCALBListener")
    listener.update(
        {
            "Port": 443,
            "Protocol": "HTTPS",
            "SslPolicy": ALB_SSL_POLICY,
            "Certificates": [{"CertificateArn": {"Ref": "VncCertificateArn"}}],
        }
    )
    rule = edit.properties("VNCALBListenerRule")
    rule["Conditions"] = [
        c for c in rule.get("Conditions", []) if c.get("Field") != "http-header"
    ]

    edit.remove_resources(_AI_REMOVED, "not offered in GovCloud")
    edit.remove_parameters(
        [
            "CloudFrontPriceClass",
            "CloudFrontAllowedGeos",
            "WebAppCustomDomainName",
            "WebAppCustomDomainCertificateArn",
            "WebAppOriginAccessControlId",
        ],
        "CloudFront is not offered",
    )
    edit.add_outputs(
        {
            "VncTokenSigningSecretArn": {
                "Description": "The secret the live view's tokens are signed with, from "
                "which the Virtual Participant stack derives each participant's key.",
                "Value": {"Ref": "VncEdgeTokenSigningSecret"},
            },
            "VncLoadBalancerDNSName": {
                "Description": "DNS name of the live view's load balancer",
                "Value": {"Fn::GetAtt": ["VNCALB", "DNSName"]},
            },
        }
    )
    for name, description in (
        ("CloudfrontEndpoint", "URL of the web UI, on the REST API's prod stage"),
        ("CloudFrontDomainName", "Host and stage path the web UI is served on"),
    ):
        if isinstance(edit.outputs.get(name), dict):
            edit.outputs[name]["Description"] = description


# ──────────────────────────────────────────────────────────────
# The AI stack's nested templates
# ──────────────────────────────────────────────────────────────


def ai_realtime(edit: TemplateEdit, options: TransformOptions) -> None:
    # Every media type is binary, so the web UI's images, fonts and zips pass
    # through the S3 proxy intact. The API functions read base64 request bodies
    # (lma_api.identity) and answer with text, which API Gateway passes through.
    edit.properties("RestApi")["BinaryMediaTypes"] = ["*/*"]


def ai_api(edit: TemplateEdit, options: TransformOptions) -> None:
    for name, body in fragments.web_ui_proxy_parameters().items():
        edit.add_parameter(name, body)
    edit.conditions.update(fragments.web_ui_proxy_conditions())
    edit.add_resources(fragments.web_ui_proxy_resources())
    # With every media type binary, a MOCK integration's empty body is
    # converted unless it is declared text (the preflight answered 500 in IDP).
    edit.properties("OpOptionsMethod")["Integration"]["ContentHandling"] = (
        "CONVERT_TO_TEXT"
    )
    # A deployment snapshots the API only when it is created, so each GovCloud
    # copy names its deployments after the hash of the methods it adds: a
    # release that changes them deploys the stage again on an update.
    methods = {
        k: edit.resource(k)
        for k in ("WebUIRootMethod", "WebUIProxyMethod", "OpOptionsMethod")
    }
    digest = hashlib.sha256(json.dumps(methods, sort_keys=True).encode()).hexdigest()[
        :8
    ]
    for deployment in (
        "RestApiDeploymentRegional94af7570",
        "RestApiDeploymentPrivate5d3290e3",
    ):
        body = edit.resource(deployment)
        deps = body.get("DependsOn") or []
        deps = [deps] if isinstance(deps, str) else list(deps)
        body["DependsOn"] = deps + ["WebUIRootMethod", "WebUIProxyMethod"]
        renamed = f"{deployment[:-8]}Gov{digest}"
        edit.resources[renamed] = edit.resources.pop(deployment)
        if not edit.replace_ref(deployment, {"Ref": renamed}):
            raise TransformError(f"{edit.name}: nothing refers to {deployment}")
        edit.report.notes.append(
            f"{deployment} is {renamed} (the web UI methods' hash)"
        )


# ──────────────────────────────────────────────────────────────
# WebSocket transcriber
# ──────────────────────────────────────────────────────────────

_TRANSCRIBER_REMOVED = [
    "WebSocketCloudFrontDistribution",
    "CloudFrontOriginRequestPolicy",
    "CloudFrontOriginFacingPrefixList",
    "CloudFrontPrefixListLookupFunction",
    "CloudFrontPrefixListLookupFunctionLogGroup",
    "CloudFrontPrefixListLookupRole",
    "CustomHeaderNameSecret",
    "CustomHeaderValueSecret",
]


def transcriber(edit: TemplateEdit, options: TransformOptions) -> None:
    _add_govcloud_parameters(
        edit,
        ["TranscriberDomainName", "TranscriberCertificateArn", "PublicIngressCidr"],
        nested=True,
    )
    endpoint = {"Fn::Sub": "wss://${TranscriberDomainName}/api/v1/ws"}
    edit.outputs["WebSocketEndpoint"]["Value"] = endpoint
    settings = edit.properties("UpdateLMASettingsWithWSEndpoint").get(
        "LCASettingsKeyValuePairs"
    )
    if not isinstance(settings, dict) or "WSEndpoint" not in settings:
        raise TransformError(
            f"{edit.name}: UpdateLMASettingsWithWSEndpoint has no WSEndpoint"
        )
    settings["WSEndpoint"] = endpoint

    sg = edit.properties("TranscribingWebsocketLoadBalancerSecurityGroup")
    sg["GroupDescription"] = (
        "Security group for the WebSocket transcriber load balancer"
    )
    sg["SecurityGroupIngress"] = [
        {
            "IpProtocol": "tcp",
            "FromPort": 443,
            "ToPort": 443,
            "CidrIp": {"Ref": "PublicIngressCidr"},
            "Description": "HTTPS from PublicIngressCidr",
        }
    ]
    edit.properties("TranscribingWebsocketLoadBalancerListener").update(
        {
            "Port": 443,
            "Protocol": "HTTPS",
            "SslPolicy": ALB_SSL_POLICY,
            "Certificates": [{"CertificateArn": {"Ref": "TranscriberCertificateArn"}}],
        }
    )
    host = {
        "Field": "host-header",
        "HostHeaderConfig": {"Values": [{"Ref": "TranscriberDomainName"}]},
    }
    for name in (
        "TranscribingWebsocketLoadBalancerListenerRule1",
        "TranscribingWebsocketLoadBalancerListenerRule2",
    ):
        props = edit.properties(name)
        conditions = [
            c
            for c in props.get("Conditions", [])
            if c.get("Field") not in ("host-header", "http-header")
        ]
        props["Conditions"] = [copy.deepcopy(host)] + conditions
    edit.remove_resources(_TRANSCRIBER_REMOVED, "not offered in GovCloud")
    edit.remove_parameters(["CloudFrontPriceClass"], "CloudFront is not offered")
    edit.add_outputs(
        {
            "TranscriberLoadBalancerDNSName": {
                "Description": "DNS name of the transcriber's load balancer",
                "Value": {
                    "Fn::GetAtt": ["TranscribingWebsocketLoadBalancer", "DNSName"]
                },
            }
        }
    )


# ──────────────────────────────────────────────────────────────
# Virtual Participant
# ──────────────────────────────────────────────────────────────


def vp(edit: TemplateEdit, options: TransformOptions) -> None:
    _restrict_vp_launch_type(edit)
    edit.restrict_parameter(
        "VoiceAssistantProvider",
        drop=["amazon_nova_sonic"],
        default="none",
        reason="Amazon Nova Sonic is not offered in GovCloud",
    )
    edit.add_parameter(
        "VncTokenSigningSecretArn",
        {
            "Type": "String",
            "Default": "",
            "Description": "The secret the live view's tokens are signed with. Only the "
            "stack's live view key function reads it; each Virtual Participant task is "
            "given the key of its own participant.",
        },
    )
    edit.conditions["HasVncTokenSigningSecret"] = {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "VncTokenSigningSecretArn"}, ""]}]
    }
    task_definition = edit.properties("TaskDefinition")
    replaced = False
    checked = False
    for container in task_definition.get("ContainerDefinitions", []):
        for variable in container.get("Environment", []):
            if variable.get("Name") == "BEDROCK_DOM_RESOLVER_MODEL_ID":
                value = variable.get("Value")
                if value not in GOVCLOUD_MODELS:
                    raise TransformError(
                        f"{edit.name}: BEDROCK_DOM_RESOLVER_MODEL_ID is {value!r}"
                    )
                variable["Value"] = GOVCLOUD_MODELS[value]
                replaced = True
        if any(
            v.get("Name") == "ALB_LISTENER_ARN"
            for v in container.get("Environment", [])
        ):
            # The task checks each viewer's token itself, with the key the launch
            # path gives it (VNC_VIEWER_KEY, below).
            container["Environment"].append(
                {"Name": "VNC_VIEWER_TOKEN_CHECK", "Value": "true"}
            )
            checked = True
    if not replaced:
        raise TransformError(
            f"{edit.name}: TaskDefinition sets no BEDROCK_DOM_RESOLVER_MODEL_ID"
        )
    if not checked:
        raise TransformError(
            f"{edit.name}: no TaskDefinition container sets ALB_LISTENER_ARN"
        )
    _vp_viewer_keys(edit)


def _vp_viewer_keys(edit: TemplateEdit) -> None:
    """Give each Virtual Participant task the live view key of its own participant.

    The key function (:func:`fragments.vnc_viewer_key_resources`) derives it from
    the deployment's signing secret; the state machine's RunTask and the
    scheduler function's scheduled RunTask pass it to the task as VNC_VIEWER_KEY.
    """
    edit.add_resources(fragments.vnc_viewer_key_resources())
    key_function_arn = {"Fn::GetAtt": ["VncViewerKeyFunction", "Arn"]}
    invoke_policy = {
        "PolicyName": "InvokeVncViewerKeyFunction",
        "PolicyDocument": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "lambda:InvokeFunction",
                    "Resource": key_function_arn,
                }
            ],
        },
    }

    # The state machine: DeriveVncViewerKey ahead of RunTask, and the override.
    definition = edit.properties("LMAVirtualParticipantSchedulerStateMachine").get(
        "DefinitionString"
    )
    try:
        variables = definition["Fn::Sub"][1]
        dispatch_name = variables["DispatchStateName"]["Fn::If"]
        dispatch_states = variables["DispatchStates"]["Fn::If"]
    except (KeyError, IndexError, TypeError) as error:
        raise TransformError(
            f"{edit.name}: the state machine's dispatch substitutions are not as expected"
        ) from error
    if dispatch_name[2] != "RunTask":
        raise TransformError(
            f"{edit.name}: the ECS dispatch state is {dispatch_name[2]!r}"
        )
    dispatch_name[2] = "DeriveVncViewerKey"
    ecs_states = dispatch_states[2]
    text = ecs_states.get("Fn::Sub") if isinstance(ecs_states, dict) else None
    if not isinstance(text, str) or not text.startswith('"RunTask": {'):
        raise TransformError(
            f"{edit.name}: the ECS dispatch states do not start with RunTask"
        )
    anchor = (
        '{ "Name": "ENABLE_VIDEO_RECORDING", "Value.$": "$.data.enableVideoRecording" }'
    )
    if text.count(anchor) != 1:
        raise TransformError(
            f"{edit.name}: RunTask's ENABLE_VIDEO_RECORDING override not found once"
        )
    text = text.replace(anchor, f"{anchor}, {fragments.VNC_VIEWER_KEY_OVERRIDE}")
    ecs_states["Fn::Sub"] = fragments.VNC_VIEWER_KEY_STATES + text
    edit.properties("LMAVirtualParticipantSchedulerStateMachineRole").setdefault(
        "Policies", []
    ).append(copy.deepcopy(invoke_policy))

    # The scheduler function: scheduled launches ask the key function too.
    scheduler = edit.properties("VirtualParticipantSchedulerFunction")
    variables = scheduler.get("Environment", {}).get("Variables")
    code = scheduler.get("Code", {}).get("ZipFile", "")
    if not isinstance(variables, dict) or "VNC_VIEWER_KEY_FUNCTION_ARN" not in code:
        raise TransformError(
            f"{edit.name}: VirtualParticipantSchedulerFunction does not read "
            "VNC_VIEWER_KEY_FUNCTION_ARN"
        )
    variables["VNC_VIEWER_KEY_FUNCTION_ARN"] = key_function_arn
    edit.properties("VirtualParticipantSchedulerRole").setdefault(
        "Policies", []
    ).append(copy.deepcopy(invoke_policy))


# ──────────────────────────────────────────────────────────────
# Bedrock knowledge base
# ──────────────────────────────────────────────────────────────


def kb(edit: TemplateEdit, options: TransformOptions) -> None:
    """S3 Vectors -> OpenSearch Serverless (GovCloud has no AWS::S3Vectors::* types)."""
    role = edit.properties("KnowledgeBaseServiceRole")
    kept = []
    for policy in role.get("Policies", []):
        if isinstance(policy, dict) and policy.get("PolicyName") == "s3-vectors-access":
            kept.append(
                {
                    "PolicyName": "opensearch-serverless-access",
                    "PolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Sid": "OpenSearchServerlessAPIAccess",
                                "Effect": "Allow",
                                "Action": "aoss:APIAccessAll",
                                "Resource": {"Fn::GetAtt": ["OSSCollection", "Arn"]},
                            }
                        ],
                    },
                }
            )
            continue
        kept.append(policy)
    role["Policies"] = kept
    knowledge_base = edit.properties("KnowledgeBaseS3Vectors")
    knowledge_base["StorageConfiguration"] = (
        fragments.opensearch_storage_configuration()
    )
    knowledge_base["Description"] = (
        "LMA Bedrock Knowledge Base with OpenSearch Serverless"
    )
    knowledge_base["Name"] = {"Fn::Sub": "${AWS::StackName}-OpenSearchServerless"}
    edit.resource("KnowledgeBaseS3Vectors").pop("Metadata", None)
    edit.resource("KnowledgeBaseS3Vectors")["DependsOn"] = ["OSSIndex"]
    edit.add_resources(fragments.opensearch_knowledge_base_resources())
    edit.remove_resources(
        [
            "S3VectorBucket",
            "S3VectorIndex",
            "S3VectorBucketName",
            "GetS3VectorBucketNameFunction",
            "GetS3VectorBucketNameFunctionLogGroup",
            "GetS3VectorBucketNameFunctionRole",
        ],
        "S3 Vectors is not offered in GovCloud",
    )
    edit.remove_parameters(
        ["pS3VectorBucketName", "pS3VectorIndexName"], "S3 Vectors is not offered"
    )
    edit.add_outputs(
        {
            "OpenSearchCollectionArn": {
                "Description": "The OpenSearch Serverless collection holding the knowledge base's vectors",
                "Value": {"Fn::GetAtt": ["OSSCollection", "Arn"]},
            }
        }
    )
    edit.template["Description"] = str(edit.template.get("Description", "")).replace(
        "(S3 Vectors)", "(OpenSearch Serverless)"
    )


def bedrockagent(edit: TemplateEdit, options: TransformOptions) -> None:
    parameter = next(
        (
            n
            for n, p in edit.parameters.items()
            if isinstance(p, dict) and p.get("Default") in GOVCLOUD_MODELS
        ),
        None,
    )
    if parameter is None:
        raise TransformError(
            f"{edit.name}: no parameter defaults to a global. model id"
        )
    edit.set_parameter_default(
        parameter,
        GOVCLOUD_MODELS[edit.parameters[parameter]["Default"]],
        "us-gov. inference profile",
    )


def ai_lambda_resolvers(edit: TemplateEdit, options: TransformOptions) -> None:
    """Sign each live view token with its participant's key.

    The Virtual Participant's task checks the token with that key (see
    :func:`_vp_viewer_keys`), not with the deployment secret.
    """
    variables = (
        edit.properties("VncEdgeTokenFunction").get("Environment", {}).get("Variables")
    )
    if not isinstance(variables, dict) or "SIGNING_SECRET_ARN" not in variables:
        raise TransformError(
            f"{edit.name}: VncEdgeTokenFunction has no SIGNING_SECRET_ARN"
        )
    variables["VIEWER_TOKEN_KEY_SCOPE"] = "participant"


def _no_changes(edit: TemplateEdit, options: TransformOptions) -> None:
    """A template with nothing GovCloud lacks beyond what :func:`common` handles."""


RULES: Dict[str, Rule] = {
    "main": main,
    "ai": ai,
    "ai_realtime": ai_realtime,
    "ai_api": ai_api,
    "transcriber": transcriber,
    "vp": vp,
    "kb": kb,
    "bedrockagent": bedrockagent,
    "llm_template": _no_changes,
    "chat_button": _no_changes,
    "nova_sonic_config": _no_changes,
    "cognito": _no_changes,
    "ai_lambda_images": _no_changes,
    "ai_lambda_resolvers": ai_lambda_resolvers,
    "ai_meeting_events": _no_changes,
    "meetingassist": _no_changes,
    "vpc": _no_changes,
    "browser_extension": _no_changes,
    "desktop_capture": _no_changes,
}

#: Kinds that a GovCloud deployment never creates (their parent's resource is
#: removed), so they are neither transformed nor published.
EXCLUDED_KINDS = frozenset({"asr", "ai_aws_context"})


def common(edit: TemplateEdit, options: TransformOptions) -> None:
    """The changes every template gets, after its own rule."""
    edit.apply_static_conditions()
    # CloudFront invalidations and its service principal: nothing to name.
    edit.drop_statements(
        _is_cloudfront_statement, "CloudFront is not offered in GovCloud"
    )
    # Cognito's hosted UI is on the FIPS endpoint in GovCloud.
    edit.rewrite_strings(
        r"\.auth\.\$\{AWS::Region\}\.amazoncognito\.com",
        ".auth-fips.${AWS::Region}.amazoncognito.com",
        "Cognito hosted UI on auth-fips",
    )
    edit.remove_unused_conditions()
    metadata = edit.template.setdefault("Metadata", {})
    metadata["LmaGovCloud"] = {"Region": SUPPORTED_REGION}
    edit.append_description("(AWS GovCloud (US))")
    edit.tidy_empty_sections()
