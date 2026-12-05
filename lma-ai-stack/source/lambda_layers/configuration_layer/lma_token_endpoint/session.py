# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The HTTPS session token requests are sent with: to public peers only, and with no proxy.

:func:`lma_token_endpoint.validate_token_url` checks what the host resolves to
before the request; :class:`PublicPeerHTTPSConnection` checks the address the
socket is actually connected to, with the same rule, before the TLS handshake,
so a host that resolves differently between the two is refused and nothing is
sent to it.

Needs ``requests`` (and the ``urllib3`` it brings), which this layer does not
carry: only a function that bundles them imports this module. The OAuth manager
and the meeting assistant do.
"""

from __future__ import annotations

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

import lma_token_endpoint as endpoint


class PublicPeerHTTPSConnection(HTTPSConnection):
    """An HTTPS connection that sends nothing unless the address it connected to is public."""

    def _new_conn(self):
        sock = super()._new_conn()
        try:
            peer = sock.getpeername()[0]
        except OSError:
            peer = ""
        # Looked up on the module at each call, so the rule is the one
        # validate_token_url applies.
        if not peer or not endpoint._is_public(peer):  # pylint: disable=protected-access
            sock.close()
            raise NewConnectionError(self, "the token endpoint is not on a public internet address")
        return sock


class PublicPeerHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = PublicPeerHTTPSConnection


class PublicPeerAdapter(HTTPAdapter):
    """Sends https requests through PublicPeerHTTPSConnection."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme,
            "https": PublicPeerHTTPSConnectionPool,
        }


class NoPlainHTTPAdapter(HTTPAdapter):
    """Sends nothing: token requests go over https only."""

    def send(self, request, *args, **kwargs):
        raise requests.exceptions.InvalidSchema("token requests are sent over https only")


def token_session() -> requests.Session:
    """A session for token requests: https only, to public peers, with no proxy.

    Send each request with ``allow_redirects=False``: a redirect is answered as
    a refusal, never followed.
    """
    session = requests.Session()
    # A proxy from the environment would be the peer instead of the endpoint.
    session.trust_env = False
    session.mount("https://", PublicPeerAdapter())
    session.mount("http://", NoPlainHTTPAdapter())
    return session
