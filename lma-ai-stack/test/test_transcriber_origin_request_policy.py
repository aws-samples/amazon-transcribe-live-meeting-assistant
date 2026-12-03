# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The WebSocket transcriber's distribution forwards the subprotocol header (no AWS).

A client may offer its tokens as WebSocket subprotocols instead of query
parameters (lma-websocket-transcriber-stack/source/app/src/utils/token-protocol.ts,
docs/websocket-streaming-api.md section 4). The subprotocols travel in the
`Sec-WebSocket-Protocol` request header, which CloudFront passes to the origin
only when the origin request policy names it, so this checks that the policy
does, that it still names the two headers a WebSocket upgrade needs, and that
it stays within CloudFront's quota of 10 headers per origin request policy.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ai_stack_templates import load

REPO_ROOT = Path(__file__).resolve().parents[2]
TRANSCRIBER = (
    REPO_ROOT / "lma-websocket-transcriber-stack" / "deployment" / "lma-websocket-transcriber.yaml"
)


@pytest.fixture(scope="module")
def resources() -> dict:
    return load(TRANSCRIBER)["Resources"]


def _forwarded_headers(resources: dict) -> list[str]:
    distribution = resources["WebSocketCloudFrontDistribution"]["Properties"]["DistributionConfig"]
    policy_ref = distribution["DefaultCacheBehavior"]["OriginRequestPolicyId"]
    assert policy_ref == {"Ref": "CloudFrontOriginRequestPolicy"}, policy_ref
    config = resources["CloudFrontOriginRequestPolicy"]["Properties"]["OriginRequestPolicyConfig"]
    headers = config["HeadersConfig"]
    assert headers["HeaderBehavior"] == "whitelist", headers
    return headers["Headers"]


def test_the_distribution_forwards_the_websocket_subprotocol_header(resources: dict) -> None:
    headers = {h.lower() for h in _forwarded_headers(resources)}
    assert "sec-websocket-protocol" in headers
    assert {"sec-websocket-key", "sec-websocket-version"} <= headers


def test_the_origin_request_policy_stays_within_the_header_quota(resources: dict) -> None:
    headers = _forwarded_headers(resources)
    assert len(headers) <= 10, headers
    assert len({h.lower() for h in headers}) == len(headers), headers
