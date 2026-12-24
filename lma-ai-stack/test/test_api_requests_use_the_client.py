# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every backend reaches the LMA API through its language's one client.

A backend calls the API with its IAM role, so a request it builds itself is
recognisable by its signature: it is signed for the ``appsync`` service. Only
the clients may do that:

* Python: ``lma_api_client`` (configuration layer), with the gql clients built
  on it (``appsync_utils`` in the transcript enrichment layer, and the meeting
  assistant's ``asst_gql_client``), and the SDK's ``client.api``;
* TypeScript: ``lma-api.ts``, one copy each in the transcriber and the Virtual
  Participant (test_api_client_copies_agree.py).

Each of those sends to AppSync by default and to the REST API when
``LMA_API_TRANSPORT`` says so, which is why a request built anywhere else would
stay on AppSync when a stack moves off it. Tests are not scanned (they build
requests to probe the API), nor are the clients that call the API with a
signed-in user's token (the web UI, the browser extension, the desktop app),
which do not sign for ``appsync``.

The AppSync Events API (the MCP command channel to the Virtual Participant) is
not the GraphQL API and is signed for ``appsync`` too; its callers are listed
with the exact number of signatures each holds, so a GraphQL request added to
one of those files still fails here.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

#: A request signed for the appsync service, in each form the repository has used.
SIGNED_FOR_APPSYNC = re.compile(
    r"SigV4Auth\((?:[^()]|\([^()]*\))*?['\"]appsync['\"]"  # botocore
    r"|AppSyncIAMAuthentication\("  # gql's AppSync auth
    r"|service:\s*['\"]appsync['\"]"  # aws-sigv4-fetch, @smithy/signature-v4
    r"|AIOHTTPTransport\(|RequestsHTTPTransport\(",  # gql's HTTP transports, AppSync-signed here
    re.S,
)

CLIENTS = {
    "lma-ai-stack/source/lambda_layers/configuration_layer/lma_api_client/__init__.py",
    "lma-ai-stack/source/lambda_layers/transcript_enrichment_layer/appsync_utils/aio_gql_client.py",
    "lma-ai-stack/source/lambda_layers/transcript_enrichment_layer/appsync_utils/requests_gql_client.py",
    "lma-meetingassist-setup-stack/src/asst_gql_client.py",
    "lib/lma_sdk/lma_sdk/operations/api.py",
    "lma-websocket-transcriber-stack/source/app/src/lma-api.ts",
    "lma-virtual-participant-stack/backend/src/lma-api.ts",
}

#: The AppSync Events API's callers: file -> the number of appsync signatures in it.
EVENTS_API = {
    "lma-meetingassist-setup-stack/src/strands_meeting_assist_function.py": 2,
    "lma-virtual-participant-stack/backend/src/events-api-client.ts": 1,
}

SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs")

#: Not backends: tests, and clients calling with a signed-in user's token.
EXCLUDED = re.compile(
    r"(^|/)(test_[^/]*\.py|conftest\.py|[^/]*_fakes\.py|[^/]*\.test\.[jt]sx?|[^/]*\.spec\.[jt]sx?)$"
    r"|(^|/)(tests?|__tests__|e2e|node_modules|dist)/"
    r"|^integ-tests/"
    r"|^lma-ai-stack/source/ui/"
    r"|^lma-browser-extension-stack/"
    r"|^lma-desktop-capture-app-stack/"
)


def _sources() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return sorted(p for p in listed if p.endswith(SOURCE_SUFFIXES) and not EXCLUDED.search(p))


def _signatures(path: str) -> int:
    try:
        text = (REPO / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0
    return len(SIGNED_FOR_APPSYNC.findall(text))


def test_no_backend_builds_its_own_appsync_request():
    found = {path: n for path in _sources() if (n := _signatures(path))}
    outside = sorted(set(found) - CLIENTS - set(EVENTS_API))
    assert outside == [], (
        "These files sign their own AppSync request; send it through the API client "
        "(lma_api_client, appsync_utils, the SDK's client.api, or lma-api.ts) instead: "
        + ", ".join(outside)
    )


def test_events_api_callers_hold_only_their_events_requests():
    for path, expected in EVENTS_API.items():
        assert _signatures(path) == expected, (
            f"{path} signs {_signatures(path)} AppSync requests, not {expected}: a GraphQL "
            "request there must go through the API client"
        )


def test_every_listed_client_exists():
    for path in CLIENTS | set(EVENTS_API):
        assert (REPO / path).is_file(), path


def test_the_pattern_recognises_each_form_of_signature():
    for snippet in (
        'SigV4Auth(session.get_credentials(), "appsync", session.region_name)',
        "SigV4Auth(\n    signing_session.get_credentials(), 'appsync', region\n)",
        "auth = AppSyncIAMAuthentication(host=host)",
        "createSignedFetcher({ service: 'appsync', region })",
        "new SignatureV4({\n    service: 'appsync',\n    region,",
        "RequestsHTTPTransport(url=url, auth=auth)",
    ):
        assert SIGNED_FOR_APPSYNC.search(snippet), snippet
    assert not SIGNED_FOR_APPSYNC.search('SigV4Auth(credentials, "execute-api", region)')


def test_the_scan_covers_the_backends():
    sources = set(_sources())
    for path in (
        "lma-ai-stack/source/lambda_functions/agenda_deriver/index.py",
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tools/appsync_client.py",
        "lma-meetingassist-setup-stack/src/troubleshooting_agent_function.py",
        "lma-virtual-participant-stack/backend/src/status-manager.ts",
        "lma-websocket-transcriber-stack/source/app/src/consent/appsync.ts",
        "lib/lma_sdk/lma_sdk/operations/virtual_participant.py",
        "utilities/load-simulator/lma_load/drivers/vp_loader_driver.py",
    ):
        assert path in sources, path
