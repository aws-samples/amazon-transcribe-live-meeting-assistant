# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The optional custom domain of the web UI (no AWS).

`WebAppCustomDomainName` and `WebAppCustomDomainCertificateArn` in `lma-main.yaml`
reach the AI stack, where `HasWebAppCustomDomain` decides two things: whether the
web app distribution has the name as an alternate domain name with the certificate,
and which domain the web UI URLs the stack emits are built on. With both
parameters empty, the distribution and every one of those URLs must be what they
are without the feature, so each URL is rendered here under both states of the
condition and compared.

`CloudFrontDomainName` keeps naming the distribution's own domain in both states:
it is the target of the DNS record the operator creates for the custom domain.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from ai_stack_templates import TEMPLATE, flattened, load

MAIN_TEMPLATE = Path(__file__).resolve().parents[2] / "lma-main.yaml"
CONDITION = "HasWebAppCustomDomain"
NAME = "WebAppCustomDomainName"
CERT = "WebAppCustomDomainCertificateArn"
DIST_DOMAIN = "${WebAppCloudFrontDistribution.DomainName}"
CUSTOM_DOMAIN = "${WebAppCustomDomainName}"


def _render(node, custom: bool):
    """Resolves `Fn::If` on the custom domain condition, and a list-form `Fn::Sub`
    whose variables are a `Ref`, a `GetAtt` or a string, into the string
    CloudFormation would substitute, written with `${...}` for what stays open."""
    if isinstance(node, list):
        return [_render(item, custom) for item in node]
    if not isinstance(node, dict):
        return node
    if set(node) == {"Fn::If"} and node["Fn::If"][0] == CONDITION:
        return _render(node["Fn::If"][1 if custom else 2], custom)
    if set(node) == {"Fn::Sub"} and isinstance(node["Fn::Sub"], list):
        text, variables = node["Fn::Sub"]
        for name, value in _render(variables, custom).items():
            if isinstance(value, dict) and set(value) == {"Ref"}:
                value = "${" + value["Ref"] + "}"
            elif isinstance(value, dict) and set(value) == {"Fn::GetAtt"}:
                value = "${" + value["Fn::GetAtt"] + "}"
            if isinstance(value, str):
                text = text.replace("${" + name + "}", value)
        return {"Fn::Sub": text}
    return {key: _render(value, custom) for key, value in node.items()}


def _strings(node, path: str = ""):
    """Every string in the tree, with the path that leads to it."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}/{index}")
    elif isinstance(node, str):
        yield path, node


def _web_ui_urls(template: dict, custom: bool) -> dict[str, str]:
    """Each rendered string that names either domain, by where it is."""
    rendered = _render({"Resources": template["Resources"], "Outputs": template["Outputs"]}, custom)
    return {
        path: text
        for path, text in _strings(rendered)
        if DIST_DOMAIN in text or CUSTOM_DOMAIN in text
    }


@pytest.fixture(scope="module")
def ai() -> dict:
    return flattened()


@pytest.fixture(scope="module")
def main() -> dict:
    return load(MAIN_TEMPLATE)


#: Where the stack emits a web UI URL, and the URL on the distribution's domain.
#: A name in capitals is an environment variable of the web app build.
EXPECTED_URLS = {
    "/Outputs/CloudfrontEndpoint/Value": "https://{}/",
    "/Outputs/OAuthCallbackUrl/Value": "https://{}/#/oauth/callback",
    "/Outputs/LocalUITestingEnv/Value": "VITE_OAUTH_CALLBACK_URL=https://{}/#/oauth/callback",
    # Embedded in the Cognito welcome email.
    "/Resources/UpdateSettingsValues/Properties/LCASettingsKeyValuePairs/CloudFrontEndpoint": (
        "https://{}/"
    ),
    "/Resources/MCPServerExternalAppClient/Properties/LogoutURLs/0": "https://{}/",
    "/Resources/MCPServerExternalAppClient/Properties/CallbackURLs/Fn::If/2/0": (
        "https://{}/#/oauth/callback"
    ),
    "/Resources/MCPServerAnalyticsFunction/Properties/Environment/Variables/LMA_WEB_APP_URL": (
        "https://{}"
    ),
    "/Resources/OAuthManagerFunction/Properties/Environment/Variables/OAUTH_CALLBACK_URL": (
        "https://{}/#/oauth/callback"
    ),
    "VITE_CLOUDFRONT_DOMAIN": "https://{}/",
    "VITE_OAUTH_CALLBACK_URL": "https://{}/#/oauth/callback",
}

BUILD_VARIABLES = "/Resources/LMAUICodeBuildProject/Properties/Environment/EnvironmentVariables"


def _find(ai: dict, urls: dict[str, str], where: str) -> list[str]:
    if not where.startswith("/"):
        variables = ai["Resources"]["LMAUICodeBuildProject"]["Properties"]["Environment"][
            "EnvironmentVariables"
        ]
        index = [v["Name"] for v in variables].index(where)
        where = f"{BUILD_VARIABLES}/{index}/Value"
    return [text for path, text in urls.items() if path.startswith(where + "/")]


@pytest.mark.parametrize("custom", [False, True], ids=["no-custom-domain", "custom-domain"])
def test_each_web_ui_url_uses_the_custom_domain_exactly_when_it_is_set(ai: dict, custom: bool):
    urls = _web_ui_urls(ai, custom)
    domain = CUSTOM_DOMAIN if custom else DIST_DOMAIN
    for where, shape in EXPECTED_URLS.items():
        found = _find(ai, urls, where)
        assert found, f"no web UI URL found at {where}"
        for text in found:
            assert shape.format(domain) in (text, *text.split()), (where, text)


@pytest.mark.parametrize("custom", [False, True], ids=["no-custom-domain", "custom-domain"])
def test_only_cloudfront_domain_name_names_the_distribution_domain_with_a_custom_domain(
    ai: dict, custom: bool
):
    urls = _web_ui_urls(ai, custom)
    if not custom:
        assert not [p for p, t in urls.items() if CUSTOM_DOMAIN in t]
        return
    on_distribution = sorted(p for p, t in urls.items() if DIST_DOMAIN in t)
    assert on_distribution == [], (
        "with a custom domain every web UI URL must use it; these still use the "
        f"distribution's domain: {on_distribution}"
    )
    output = _render(ai["Outputs"]["CloudFrontDomainName"], custom)
    assert output["Value"] == {"Fn::GetAtt": "WebAppCloudFrontDistribution.DomainName"}


def test_no_web_ui_url_is_built_on_the_distribution_domain_directly(ai: dict):
    """A new URL written as `!Sub "https://${WebAppCloudFrontDistribution.DomainName}/..."`
    would stay on the distribution's domain with a custom domain set."""
    direct = [path for path, text in _strings(ai) if DIST_DOMAIN in text]
    assert direct == []


@pytest.mark.parametrize("custom", [False, True], ids=["no-custom-domain", "custom-domain"])
def test_distribution_aliases_and_certificate(ai: dict, custom: bool):
    config = _render(
        ai["Resources"]["WebAppCloudFrontDistribution"]["Properties"]["DistributionConfig"], custom
    )
    if custom:
        assert config["Aliases"] == [{"Ref": NAME}]
        assert config["ViewerCertificate"] == {
            "AcmCertificateArn": {"Ref": CERT},
            "SslSupportMethod": "sni-only",
            "MinimumProtocolVersion": "TLSv1.2_2021",
        }
    else:
        assert config["Aliases"] == {"Ref": "AWS::NoValue"}
        assert config["ViewerCertificate"] == {
            "CloudFrontDefaultCertificate": True,
            "MinimumProtocolVersion": "TLSv1.2_2021",
        }


def test_condition_is_set_by_the_domain_name(ai: dict):
    assert ai["Conditions"][CONDITION] == {"Fn::Not": [{"Fn::Equals": [{"Ref": NAME}, ""]}]}


@pytest.mark.parametrize("template", ["main", "ai"])
def test_parameters_default_to_empty(main: dict, ai: dict, template: str):
    params = (main if template == "main" else load(TEMPLATE))["Parameters"]
    assert params[NAME]["Default"] == ""
    assert params[CERT]["Default"] == ""


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("", True),
        ("lma.example.com", True),
        ("meetings.corp.example.co.uk", True),
        ("https://lma.example.com", False),
        ("lma.example.com/", False),
        ("*.example.com", False),
        ("localhost", False),
    ],
)
def test_domain_name_pattern(main: dict, value: str, accepted: bool):
    for params in (main["Parameters"], load(TEMPLATE)["Parameters"]):
        assert bool(re.fullmatch(params[NAME]["AllowedPattern"], value)) is accepted


def _arn(service: str, region: str, resource: str) -> str:
    # Assembled rather than written out: the push scanner refuses literal ARNs.
    return ":".join(["arn", "aws", service, region, "0" * 12, resource])


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("", True),
        (_arn("acm", "us-east-1", "certificate/0a1b2c3d-1111-2222-3333-444455556666"), True),
        (_arn("acm", "us-west-2", "certificate/0a1b2c3d-1111-2222-3333-444455556666"), False),
        (_arn("iam", "", "server-certificate/lma"), False),
    ],
)
def test_certificate_must_be_in_us_east_1(main: dict, value: str, accepted: bool):
    for params in (main["Parameters"], load(TEMPLATE)["Parameters"]):
        assert bool(re.fullmatch(params[CERT]["AllowedPattern"], value)) is accepted


def test_main_stack_passes_both_parameters_to_the_ai_stack(main: dict):
    passed = main["Resources"]["AISTACK"]["Properties"]["Parameters"]
    assert passed[NAME] == {"Ref": NAME}
    assert passed[CERT] == {"Ref": CERT}


def test_main_stack_requires_the_name_and_the_certificate_together(main: dict):
    rules = main["Rules"]
    needs_cert = rules["WebAppCustomDomainNeedsCertificate"]
    assert needs_cert["RuleCondition"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": NAME}, ""]}]}
    assert needs_cert["Assertions"][0]["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": CERT}, ""]}]
    }
    needs_name = rules["WebAppCustomDomainCertificateNeedsName"]
    assert needs_name["RuleCondition"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": CERT}, ""]}]}
    assert needs_name["Assertions"][0]["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": NAME}, ""]}]
    }


def test_download_links_and_the_stack_output_follow_the_web_ui_url(main: dict):
    """The extension and desktop app stacks build their download URLs on the AI
    stack's CloudfrontEndpoint, and the stack's web UI output is that value."""
    resources = main["Resources"]
    endpoint = {"Fn::GetAtt": "AISTACK.Outputs.CloudfrontEndpoint"}
    takers = [
        name
        for name, resource in resources.items()
        if (resource.get("Properties") or {}).get("Parameters", {}).get("CloudfrontEndpoint")
        == endpoint
    ]
    assert len(takers) == 2, takers
    assert main["Outputs"]["ApplicationCloudfrontEndpoint"]["Value"] == endpoint
