# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The web UI serves its third-party notice file next to index.html.

The web UI build writes ``THIRD-PARTY-LICENSES.txt`` from the packages compiled
into it (``lma-ai-stack/source/ui/scripts/third-party-notices.js``), and the stack
deploys it with the rest of the bundle. This requests it at the web UI's address
(``ApplicationCloudfrontEndpoint``; in AWS GovCloud (US) that address is the REST
API's stage) and checks that the notice file itself is answered, not the
``index.html`` the distribution answers for a key it does not have.

Read-only, seconds, no credentials beyond reading the stack's outputs.
"""

from __future__ import annotations

import urllib.request

TIMEOUT = 30
HEADER = "The Live Meeting Assistant web UI includes the following third-party software/licensing:"


def _get(url: str) -> tuple[int, str, str]:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as response:  # nosec B310 - https stack endpoint
        body = response.read().decode("utf-8")
        return response.status, response.headers.get("Content-Type", ""), body


def test_web_ui_serves_its_third_party_notices(outputs) -> None:
    url = (outputs.get("ApplicationCloudfrontEndpoint") or "").rstrip("/")
    assert url, "stack has no ApplicationCloudfrontEndpoint output"
    status, content_type, body = _get(f"{url}/THIRD-PARTY-LICENSES.txt")
    assert status == 200, status
    assert content_type.startswith("text/plain"), content_type
    assert body.startswith(HEADER), body[:200]
    assert "\n----------------\n" in body
    for heading in (
        "** elkjs; version ",
        "** dompurify; version ",
        "** @novnc/novnc; version ",
    ):
        assert heading in body, f"{heading!r} is not in the notice file"
    assert "uses it under the Eclipse Public License 2.0" in body
    assert "uses it under the Apache License 2.0" in body
