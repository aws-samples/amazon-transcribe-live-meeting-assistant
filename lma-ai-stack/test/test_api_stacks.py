# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The REST API and realtime WebSocket API stacks, checked statically (no AWS).

`lma-ai-api.yaml` and `lma-ai-realtime.yaml` are nested in the AI stack and
serve the web UI, the capture clients and the backends. These tests hold what a reader of the templates
should not have to re-derive:

* every route is authenticated except the CORS preflight: `POST /op/{field}`
  by the Lambda authorizer, `POST /iam/op/{field}` by AWS_IAM, and the
  WebSocket API's `$connect` by the same authorizer reading the
  `Sec-WebSocket-Protocol` header (never a query string); there are no other
  methods, and the preflight is a MOCK that returns headers only;
* the authorizer accepts the web UI's app client of the LMA user pool only;
* the dispatcher can invoke exactly the resolver Lambdas the route table
  names, each passed by the AI stack under its own logical id, and its
  function map names the same functions;
* access logs, where enabled, carry no header (the token travels in one);
* a PRIVATE endpoint is closed to anything but the named VPC endpoints, and
  the web ACL is associated exactly when callers are restricted;
* the Lambda permissions name the API they are for;
* nothing writes a partition or a domain suffix literally.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from ai_stack_templates import DEPLOYMENT, all_template_paths, load

REPO_ROOT = Path(__file__).resolve().parents[2]
API = load(DEPLOYMENT / "lma-ai-api.yaml")
REALTIME = load(DEPLOYMENT / "lma-ai-realtime.yaml")
PARENT = load(DEPLOYMENT / "lma-ai-stack.yaml")
RESOLVERS = load(DEPLOYMENT / "lma-ai-lambda-resolvers.yaml")
ROUTES = json.loads(
    (
        REPO_ROOT
        / "lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json"
    ).read_text(encoding="utf-8")
)
ROUTED_FUNCTIONS = sorted(ROUTES["functions"])


def _of_type(template: dict, kind: str) -> dict:
    return {
        name: resource
        for name, resource in (template.get("Resources") or {}).items()
        if resource.get("Type") == kind
    }


def _strings(node, path: str = ""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}[{index}]")
    elif isinstance(node, str):
        yield path, node


def test_both_templates_are_nested_in_the_ai_stack_and_counted_by_the_budget() -> None:
    names = {path.name for path in all_template_paths()}
    assert {"lma-ai-api.yaml", "lma-ai-realtime.yaml"} <= names
    assert PARENT["Resources"]["ApiStack"]["Properties"]["TemplateURL"].endswith("lma-ai-api.yaml")
    realtime = PARENT["Resources"]["RealtimeStack"]["Properties"]["TemplateURL"]
    assert realtime.endswith("lma-ai-realtime.yaml")


# ── the REST API ────────────────────────────────────────────────────────────


def _resource_paths() -> dict:
    """Logical id of each AWS::ApiGateway::Resource -> its full path."""
    resources = _of_type(API, "AWS::ApiGateway::Resource")

    def path(name: str) -> str:
        properties = resources[name]["Properties"]
        parent = properties["ParentId"]
        root = parent == {"Ref": "RestApiRootResourceId"}
        prefix = "" if root else path(parent["Ref"])
        return f"{prefix}/{properties['PathPart']}"

    return {name: path(name) for name in resources}


def test_the_rest_api_has_exactly_the_three_methods() -> None:
    paths = _resource_paths()
    methods = {
        (paths[m["Properties"]["ResourceId"]["Ref"]], m["Properties"]["HttpMethod"]): name
        for name, m in _of_type(API, "AWS::ApiGateway::Method").items()
    }
    assert set(methods) == {
        ("/op/{field}", "POST"),
        ("/op/{field}", "OPTIONS"),
        ("/iam/op/{field}", "POST"),
    }


def test_every_rest_method_but_the_preflight_is_authenticated() -> None:
    methods = _of_type(API, "AWS::ApiGateway::Method")
    authorizers = _of_type(API, "AWS::ApiGateway::Authorizer")
    for name, method in methods.items():
        properties = method["Properties"]
        if properties["HttpMethod"] == "OPTIONS":
            assert properties["AuthorizationType"] == "NONE"
            assert properties["Integration"]["Type"] == "MOCK", name
            continue
        kind = properties["AuthorizationType"]
        assert kind in ("CUSTOM", "AWS_IAM"), name
        if kind == "CUSTOM":
            assert properties["AuthorizerId"]["Ref"] in authorizers
        assert properties["Integration"]["Type"] == "AWS_PROXY"
        assert "ApiDispatcherFunction.Arn" in properties["Integration"]["Uri"]["Fn::Sub"]
    assert methods["OpPostMethod"]["Properties"]["AuthorizationType"] == "CUSTOM"
    assert methods["IamOpPostMethod"]["Properties"]["AuthorizationType"] == "AWS_IAM"


def test_the_rest_authorizer_reads_the_authorization_header_and_caches_briefly() -> None:
    properties = API["Resources"]["RestAuthorizer"]["Properties"]
    assert properties["Type"] == "TOKEN"
    assert properties["IdentitySource"] == "method.request.header.Authorization"
    assert 0 < properties["AuthorizerResultTtlInSeconds"] <= 300
    pattern = re.compile(properties["IdentityValidationExpression"])
    assert pattern.match("aaa.bbb.ccc") and pattern.match("Bearer aaa.bbb.ccc")
    assert not pattern.match("aaa.bbb") and not pattern.match("Basic dXNlcg==")


def test_the_preflight_names_only_the_web_uis_origin() -> None:
    integration = API["Resources"]["OpOptionsMethod"]["Properties"]["Integration"]
    [response] = integration["IntegrationResponses"]
    origin = response["ResponseParameters"]["method.response.header.Access-Control-Allow-Origin"]
    assert origin == {"Fn::Join": ["", ["'", {"Ref": "AllowedOrigins"}, "'"]]}
    assert "ResponseTemplates" not in response
    passed = PARENT["Resources"]["ApiStack"]["Properties"]["Parameters"]["AllowedOrigins"]
    assert passed["Fn::Sub"][0] == "https://${WebAppDomain}"


def test_gateway_responses_carry_no_detail_beyond_the_error_type() -> None:
    for name, response in _of_type(API, "AWS::ApiGateway::GatewayResponse").items():
        body = response["Properties"]["ResponseTemplates"]["application/json"]
        assert "$context.authorizer" not in body and "$input" not in body, name
        json_shape = re.sub(r"\$context\.error\.[A-Za-z]+", '"x"', body).replace('""x""', '"x"')
        assert json.loads(json_shape)["errors"], name


def test_the_rest_api_is_created_by_the_realtime_stack() -> None:
    """Created before the functions that call it, so they can be given its URL;
    the API stack adds its routes and stage to it."""
    assert "RestApi" not in API["Resources"]
    assert REALTIME["Resources"]["RestApi"]["Type"] == "AWS::ApiGateway::RestApi"
    parameters = PARENT["Resources"]["ApiStack"]["Properties"]["Parameters"]
    assert parameters["RestApiId"] == {"Fn::GetAtt": "RealtimeStack.Outputs.RestApiId"}
    assert parameters["RestApiRootResourceId"] == {
        "Fn::GetAtt": "RealtimeStack.Outputs.RestApiRootResourceId"
    }
    realtime = PARENT["Resources"]["RealtimeStack"]["Properties"]["Parameters"]
    assert realtime["ApiEndpointVisibility"] == {"Ref": "ApiEndpointVisibility"}


def test_a_private_api_admits_only_its_vpc_endpoints() -> None:
    properties = REALTIME["Resources"]["RestApi"]["Properties"]
    condition, policy, otherwise = properties["Policy"]["Fn::If"]
    assert condition == "IsPrivateApi" and otherwise == {"Ref": "AWS::NoValue"}
    deny = [s for s in policy["Statement"] if s["Effect"] == "Deny"]
    assert deny and deny[0]["Condition"]["StringNotEquals"]["aws:SourceVpce"] == {
        "Ref": "ApiVpcEndpointIds"
    }
    assert properties["EndpointConfiguration"]["Types"] == [{"Ref": "ApiEndpointVisibility"}]
    assert API["Parameters"]["ApiEndpointVisibility"]["AllowedValues"] == ["REGIONAL", "PRIVATE"]
    assert REALTIME["Parameters"]["ApiEndpointVisibility"]["AllowedValues"] == ["REGIONAL", "PRIVATE"]
    assert "PrivateApiNeedsEndpoints" in API["Rules"]


def test_the_web_acl_is_associated_exactly_when_callers_are_restricted() -> None:
    assert API["Conditions"]["ShouldAssociateWebAcl"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "WAFAllowedIPv4Ranges"}, "0.0.0.0/0"]}]
    }
    waf = [
        name
        for name, resource in API["Resources"].items()
        if resource["Type"].startswith("AWS::WAFv2::")
    ]
    assert sorted(waf) == ["ApiIpSet", "ApiWebAcl", "ApiWebAclAssociation"]
    assert all(API["Resources"][name]["Condition"] == "ShouldAssociateWebAcl" for name in waf)
    acl = API["Resources"]["ApiWebAcl"]["Properties"]
    assert acl["DefaultAction"] == {"Block": {}}
    assert PARENT["Resources"]["ApiStack"]["Properties"]["Parameters"]["WAFAllowedIPv4Ranges"] == {
        "Ref": "WAFAllowedIPv4Ranges"
    }


def test_the_stage_access_log_has_no_header() -> None:
    for template, stage, key in (
        (API, "RestApiStage", "AccessLogSetting"),
        (REALTIME, "RealtimeStage", "AccessLogSettings"),
    ):
        condition, setting, otherwise = template["Resources"][stage]["Properties"][key]["Fn::If"]
        assert condition == "ShouldWriteAccessLogs" and otherwise == {"Ref": "AWS::NoValue"}
        log_format = setting["Format"]
        json.loads(log_format)
        assert ".header" not in log_format.lower() and "authorization" not in log_format.lower()
        assert "$input" not in log_format and "requestOverride" not in log_format
        assert template["Parameters"]["EnableApiGatewayAccessLogs"]["Default"] == "false"


def test_the_dispatcher_reads_the_token_secret_at_start_rather_than_from_its_environment() -> None:
    variables = API["Resources"]["ApiDispatcherFunction"]["Properties"]["Environment"]["Variables"]
    assert "LMA_API_TOKEN_SECRET" not in variables
    assert variables["LMA_API_TOKEN_SECRET_ARN"] == {"Ref": "ApiPageTokenSecret"}
    assert variables["LMA_API_ALLOWED_ORIGINS"] == {"Ref": "AllowedOrigins"}
    secret = API["Resources"]["ApiPageTokenSecret"]["Properties"]
    assert secret["KmsKeyId"] == {"Ref": "CustomerManagedEncryptionKeyArn"}
    assert secret["GenerateSecretString"]["PasswordLength"] >= 32


# ── the resolver functions ──────────────────────────────────────────────────


def test_the_api_stack_takes_one_parameter_per_routed_function() -> None:
    declared = sorted(
        name[: -len("Arn")]
        for name in API["Parameters"]
        if name.endswith("FunctionArn") and name != "ApiAuthorizerFunctionArn"
    )
    assert declared == ROUTED_FUNCTIONS


def test_the_function_map_names_each_routed_function_by_its_own_parameter() -> None:
    parts = API["Resources"]["FieldFunctionMapParameter"]["Properties"]["Value"]["Fn::Join"][1]
    rendered = "".join(p if isinstance(p, str) else f"<{p['Ref']}>" for p in parts)
    mapping = json.loads(rendered)
    assert sorted(mapping) == ROUTED_FUNCTIONS
    assert all(value == f"<{name}Arn>" for name, value in mapping.items())


def test_the_dispatcher_may_invoke_exactly_the_routed_functions() -> None:
    policies = API["Resources"]["ApiDispatcherRole"]["Properties"]["Policies"]
    [invoke] = [p for p in policies if p["PolicyName"] == "ResolverInvoke"]
    [statement] = invoke["PolicyDocument"]["Statement"]
    assert statement["Action"] == ["lambda:InvokeFunction"]
    names = []
    for entry in statement["Resource"]:
        if "Fn::If" in entry:
            condition, value, otherwise = entry["Fn::If"]
            assert otherwise == {"Ref": "AWS::NoValue"}
            assert API["Conditions"][condition] == {"Fn::Not": [{"Fn::Equals": [value, ""]}]}
            entry = value
        names.append(entry["Ref"][: -len("Arn")])
    assert sorted(names) == ROUTED_FUNCTIONS
    others = [
        s
        for p in policies
        if p["PolicyName"] != "ResolverInvoke"
        for s in p["PolicyDocument"]["Statement"]
        if any(str(a).startswith("lambda:") for a in s["Action"])
    ]
    assert not others


def test_the_ai_stack_passes_each_function_under_its_own_logical_id() -> None:
    passed = PARENT["Resources"]["ApiStack"]["Properties"]["Parameters"]
    for name in ROUTED_FUNCTIONS:
        value = passed[f"{name}Arn"]
        if "Fn::If" in value:
            condition, value, otherwise = value["Fn::If"]
            assert otherwise == ""
            assert PARENT["Resources"][name]["Condition"] == condition
        target = value["Fn::GetAtt"]
        target = target.split(".", 1) if isinstance(target, str) else target
        if target[0] == "LambdaResolversStack":
            output = RESOLVERS["Outputs"][target[1].removeprefix("Outputs.")]["Value"]
            assert output == {"Fn::GetAtt": f"{name}.Arn"}, name
        else:
            assert target == [name, "Arn"], name
            assert name in PARENT["Resources"]


# ── the WebSocket API ───────────────────────────────────────────────────────


def test_only_connect_carries_the_authorizer_and_it_reads_the_subprotocol_header() -> None:
    routes = {
        r["Properties"]["RouteKey"]: r["Properties"]
        for r in _of_type(REALTIME, "AWS::ApiGatewayV2::Route").values()
    }
    assert set(routes) == {
        "$connect",
        "$disconnect",
        "$default",
        "subscribe",
        "unsubscribe",
        "ping",
    }
    assert routes["$connect"]["AuthorizationType"] == "CUSTOM"
    assert routes["$connect"]["AuthorizerId"] == {"Ref": "RealtimeAuthorizer"}
    authorizer = REALTIME["Resources"]["RealtimeAuthorizer"]["Properties"]
    assert authorizer["AuthorizerType"] == "REQUEST"
    assert authorizer["IdentitySource"] == ["route.request.header.Sec-WebSocket-Protocol"]
    assert "querystring" not in json.dumps(authorizer).lower()
    for key, route in routes.items():
        assert route["Target"] == {"Fn::Sub": "integrations/${RealtimeIntegration}"}, key


def test_the_authorizer_accepts_the_web_clients_tokens_of_the_lma_pool_only() -> None:
    variables = REALTIME["Resources"]["ApiAuthorizerFunction"]["Properties"]["Environment"][
        "Variables"
    ]
    assert variables["ALLOWED_CLIENT_IDS"] == {"Ref": "CognitoClientId"}
    assert variables["USER_POOL_ISSUER"] == {
        "Fn::Sub": "https://cognito-idp.${AWS::Region}.${AWS::URLSuffix}/${UserPoolId}"
    }
    passed = PARENT["Resources"]["RealtimeStack"]["Properties"]["Parameters"]
    assert passed["CognitoClientId"] == {"Ref": "CognitoClientId"}
    assert passed["UserPoolId"] == {"Ref": "UserPoolId"}
    assert PARENT["Resources"]["ApiStack"]["Properties"]["Parameters"][
        "ApiAuthorizerFunctionArn"
    ] == {"Fn::GetAtt": "RealtimeStack.Outputs.ApiAuthorizerFunctionArn"}


def test_publishing_is_limited_to_this_apis_connections() -> None:
    policy = REALTIME["Resources"]["RealtimePublisherPolicy"]["Properties"]["PolicyDocument"]
    [manage] = [s for s in policy["Statement"] if "execute-api:ManageConnections" in s["Action"]]
    for resource in manage["Resource"]:
        assert "${RealtimeWebSocketApi}/live/" in resource["Fn::Sub"]
        assert resource["Fn::Sub"].endswith("/@connections/*")


@pytest.mark.parametrize(
    ("template", "name"),
    [
        (API, "RestAuthorizerPermission"),
        (API, "DispatcherPermission"),
        (REALTIME, "RealtimeAuthorizerPermission"),
        (REALTIME, "RealtimeHandlerPermission"),
    ],
)
def test_each_invoke_permission_names_its_api(template: dict, name: str) -> None:
    properties = template["Resources"][name]["Properties"]
    assert properties["SourceAccount"] == {"Ref": "AWS::AccountId"}
    source = properties["SourceArn"]["Fn::Sub"]
    assert source.startswith("arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:")
    assert "${RestApiId}/" in source or "${RealtimeWebSocketApi}/" in source


# ── partitions ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("template", [API, REALTIME], ids=["api", "realtime"])
def test_no_partition_or_domain_suffix_is_written_literally(template: dict) -> None:
    literal = [
        path
        for path, text in _strings(template.get("Resources"))
        if "arn:aws:" in text or "amazonaws.com" in text
    ]
    assert not literal, literal


def test_the_mcp_api_key_rest_api_names_its_partition() -> None:
    """Its authorizer, integrations and invoke permissions (GovCloud is
    arn:aws-us-gov)."""
    checked = 0
    for name, resource in PARENT["Resources"].items():
        if resource["Type"].startswith("AWS::ApiGateway::") or (
            resource["Type"] == "AWS::Lambda::Permission" and name.startswith("MCP")
        ):
            for path, text in _strings(resource):
                checked += 1
                assert "arn:aws:" not in text, f"{name}{path}"
    assert checked


#: The intrinsic functions CloudFormation accepts in a Rules block; any other
#: fails the stack operation ("not supported in the Rules block"), which
#: cfn-lint does not report.
RULE_FUNCTIONS = {
    "Fn::And",
    "Fn::Contains",
    "Fn::EachMemberEquals",
    "Fn::EachMemberIn",
    "Fn::Equals",
    "Fn::Not",
    "Fn::Or",
    "Fn::RefAll",
    "Fn::ValueOf",
    "Fn::ValueOfAll",
}


def _functions(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key.startswith("Fn::"):
                yield key
            yield from _functions(value)
    elif isinstance(node, list):
        for value in node:
            yield from _functions(value)


@pytest.mark.parametrize(
    "path",
    [p for p in [*all_template_paths(), REPO_ROOT / "lma-main.yaml"]],
    ids=lambda p: p.name,
)
def test_rules_use_only_the_functions_cloudformation_allows_there(path) -> None:
    rules = load(path).get("Rules") or {}
    used = set(_functions(rules))
    assert used <= RULE_FUNCTIONS, sorted(used - RULE_FUNCTIONS)


def test_switching_the_endpoint_visibility_deploys_the_stage_again() -> None:
    """API Gateway applies a changed resource policy only with a new deployment."""
    deployments = _of_type(API, "AWS::ApiGateway::Deployment")
    assert {d.get("Condition") for d in deployments.values()} == {"IsRegionalApi", "IsPrivateApi"}
    chosen = API["Resources"]["RestApiStage"]["Properties"]["DeploymentId"]["Fn::If"]
    assert chosen[0] == "IsPrivateApi"
    assert API["Resources"][chosen[1]["Ref"]]["Condition"] == "IsPrivateApi"
    assert API["Resources"][chosen[2]["Ref"]]["Condition"] == "IsRegionalApi"
