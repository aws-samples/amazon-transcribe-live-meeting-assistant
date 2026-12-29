# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""websockify token plugin: admit a live-view viewer only with a valid token.

Used where the live view's load balancer is reached directly, with no
CloudFront distribution and Lambda@Edge function in front of it to check the
viewer's token (AWS GovCloud (US); see docs/govcloud-deployment.md). The token is
the one ``createVncEdgeToken`` mints
(``lma-ai-stack/source/lambda_functions/vnc_edge_token``):
``base64url(payload).base64url(HMAC-SHA256(key, payload))``, the payload
naming one Virtual Participant, its ``/vnc/<vpId>`` path and an expiry a few
minutes ahead. The check is the Lambda@Edge function's
(``edge_auth_deployer/index.py``, ``verify_token``), applied to this task's own
participant: the token's ``vpId`` and ``prefix`` must name this task's
``VIRTUAL_PARTICIPANT_ID``, so a token for any other participant is refused here
whichever task the load balancer sent the connection to (its catch-all ``/vnc/*``
rule forwards to the shared target group).

websockify reads the ``token`` query parameter of the WebSocket request and
calls :meth:`SignedViewerToken.lookup`; ``None`` refuses the connection, a
``(host, port)`` pair is where the connection goes (the local VNC server). It
runs under the system Python with the standard library only.

The key is this participant's own live view key (the minter's
``participant_key``: HMAC-SHA256 of the participant id under the deployment's
signing secret), which the launch path passes to this one task. The deployment
secret itself never reaches the task.

``--token-source`` names a file holding that key, which ``entrypoint.sh`` writes
before websockify starts. A missing or empty key refuses every viewer.
"""

import base64
import hashlib
import hmac
import json
import os
import time

#: The same ceiling the Lambda@Edge function holds: a token's expiry may not sit
#: further ahead than this, whatever the minter did.
MAX_TOKEN_LIFETIME_SECONDS = 3600

#: Where an admitted viewer is connected: the task's own VNC server.
TARGET = ("localhost", 5900)


def b64url_decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def verify_token(token, key, vp_id, now=None):
    """True when ``token`` is intact, unexpired, and issued for ``vp_id``'s path."""
    if not token or not key or not vp_id:
        return False
    parts = token.split(".")
    if len(parts) != 2:
        return False
    payload_b64, signature_b64 = parts
    try:
        provided = b64url_decode(signature_b64)
    except Exception:  # pylint: disable=broad-except
        return False
    expected = hmac.new(key.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, provided):
        return False
    try:
        payload = json.loads(b64url_decode(payload_b64))
    except Exception:  # pylint: disable=broad-except
        return False
    if not isinstance(payload, dict):
        return False
    try:
        expiry = float(payload.get("exp", 0))
    except (TypeError, ValueError):
        return False
    now = time.time() if now is None else now
    # Bounded on both sides: NaN fails every comparison, Infinity the ceiling.
    if not now < expiry <= now + MAX_TOKEN_LIFETIME_SECONDS:
        return False
    if payload.get("vpId") != vp_id:
        return False
    return payload.get("prefix") == f"/vnc/{vp_id}"


class SignedViewerToken:
    """The token plugin websockify loads (``--token-plugin lma_vnc_token.SignedViewerToken``)."""

    def __init__(self, src):
        self.source = src
        self.vp_id = os.environ.get("VIRTUAL_PARTICIPANT_ID", "")
        self._key = None

    def _read_key(self):
        if self._key is None:
            try:
                with open(self.source, encoding="utf-8") as handle:
                    self._key = handle.read().strip()
            except OSError:
                return ""
        return self._key

    def lookup(self, token):
        if verify_token(token, self._read_key(), self.vp_id):
            return TARGET
        return None
