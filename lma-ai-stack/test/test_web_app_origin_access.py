# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How the web app distribution reads its S3 bucket (no AWS).

The distribution's S3 origin uses origin access control: the main stack creates
the `AWS::CloudFront::OriginAccessControl` (the AI stack's template is at its
resource budget) and passes its id to the AI stack, whose bucket policy allows
the CloudFront service principal for distributions in the account.

The bucket policy also keeps the grant to the origin access identity for one
release, and the distribution depends on the bucket policy, so that on a stack
update the policy allows origin access control before the distribution starts
signing requests with it, and allows the identity until the distribution has
stopped using it. CloudFormation offers no other ordering guarantee here, because
the two resources do not reference each other.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ai_stack_templates import flattened, load

MAIN_TEMPLATE = Path(__file__).resolve().parents[2] / "lma-main.yaml"
S3_ORIGIN_ID = "webapp-s3-bucket"


@pytest.fixture(scope="module")
def resources() -> dict:
    return flattened()["Resources"]


@pytest.fixture(scope="module")
def statements(resources: dict) -> dict[str, dict]:
    policy = resources["WebAppBucketPolicy"]["Properties"]["PolicyDocument"]
    return {s.get("Sid", f"#{i}"): s for i, s in enumerate(policy["Statement"])}


def _s3_origins(resources: dict) -> list[dict]:
    """The web app bucket origin in each branch of the distribution's `Origins`."""
    origins = resources["WebAppCloudFrontDistribution"]["Properties"]["DistributionConfig"][
        "Origins"
    ]
    branches = origins["Fn::If"][1:] if isinstance(origins, dict) else [origins]
    found = [o for branch in branches for o in branch if o["Id"] == S3_ORIGIN_ID]
    assert len(found) == len(branches), "every Origins branch must include the web app bucket"
    return found


def _depends_on(resource: dict) -> list[str]:
    value = resource.get("DependsOn") or []
    return [value] if isinstance(value, str) else list(value)


def test_main_stack_creates_an_s3_origin_access_control_that_always_signs() -> None:
    main = load(MAIN_TEMPLATE)["Resources"]
    oac = main["WebAppOriginAccessControl"]
    assert oac["Type"] == "AWS::CloudFront::OriginAccessControl"
    config = oac["Properties"]["OriginAccessControlConfig"]
    assert config["OriginAccessControlOriginType"] == "s3"
    assert config["SigningBehavior"] == "always"
    assert config["SigningProtocol"] == "sigv4"
    # CloudFront names are account-wide; a name built from the stack name alone
    # would collide for two stacks of the same name in different Regions.
    assert "AWS::StackId" in str(config["Name"])
    passed = main["AISTACK"]["Properties"]["Parameters"]["WebAppOriginAccessControlId"]
    assert passed == {"Fn::GetAtt": "WebAppOriginAccessControl.Id"}


def test_every_s3_origin_uses_origin_access_control(resources: dict) -> None:
    for origin in _s3_origins(resources):
        assert origin["OriginAccessControlId"] == {"Ref": "WebAppOriginAccessControlId"}
        # CloudFront refuses an origin that names both, and an update that moves
        # an origin off an identity must set the identity to empty explicitly.
        assert origin["S3OriginConfig"] == {"OriginAccessIdentity": ""}


def test_bucket_policy_allows_cloudfront_service_principal_for_account_distributions(
    statements: dict[str, dict],
) -> None:
    statement = statements["AllowCloudFrontOriginAccessControl"]
    assert statement["Effect"] == "Allow"
    assert statement["Principal"] == {"Service": {"Fn::Sub": "cloudfront.${AWS::URLSuffix}"}}
    assert sorted(statement["Action"]) == ["s3:GetObject", "s3:ListBucket"]
    assert statement["Resource"] == [
        {"Fn::GetAtt": "WebAppBucket.Arn"},
        {"Fn::Sub": "${WebAppBucket.Arn}/*"},
    ]
    assert statement["Condition"] == {
        "ArnLike": {
            "aws:SourceArn": {
                "Fn::Sub": "arn:${AWS::Partition}:cloudfront::${AWS::AccountId}:distribution/*"
            }
        }
    }


def test_bucket_policy_keeps_the_origin_access_identity_grant(
    resources: dict, statements: dict[str, dict]
) -> None:
    statement = statements["AllowCloudFrontOriginAccessIdentity"]
    assert statement["Effect"] == "Allow"
    assert statement["Principal"] == {
        "CanonicalUser": {"Fn::GetAtt": "CloudFrontOriginAccessIdentity.S3CanonicalUserId"}
    }
    assert statement["Action"] == "s3:GetObject"
    assert resources["CloudFrontOriginAccessIdentity"]["Type"] == (
        "AWS::CloudFront::CloudFrontOriginAccessIdentity"
    )


def test_bucket_policy_still_requires_secure_transport(statements: dict[str, dict]) -> None:
    denies = [s for s in statements.values() if s["Effect"] == "Deny"]
    assert [s["Condition"] for s in denies] == [{"Bool": {"aws:SecureTransport": False}}]


def test_distribution_is_updated_after_the_bucket_policy(resources: dict) -> None:
    assert "WebAppBucketPolicy" in _depends_on(resources["WebAppCloudFrontDistribution"])


def test_bucket_policy_does_not_reference_the_distribution(resources: dict) -> None:
    """A reference would make the policy depend on the distribution, which with the
    DependsOn above is a circular dependency CloudFormation refuses."""
    assert "WebAppCloudFrontDistribution" not in str(resources["WebAppBucketPolicy"])


def test_missing_keys_are_answered_with_the_app_for_403_and_404(resources: dict) -> None:
    config = resources["WebAppCloudFrontDistribution"]["Properties"]["DistributionConfig"]
    mapped = {
        r["ErrorCode"]: (r["ResponseCode"], r["ResponsePagePath"])
        for r in config["CustomErrorResponses"]
    }
    assert mapped[403] == (200, "/index.html")
    assert mapped[404] == (200, "/index.html")
