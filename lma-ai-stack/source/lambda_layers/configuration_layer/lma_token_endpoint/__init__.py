# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The rules for an MCP server's OAuth token endpoint, which the backend sends token requests to.

One copy, used by every function that sends a token request to, or stores, an
MCP server's token URL:

* the OAuth manager (``initOAuthFlow`` / ``handleOAuthCallback``), for the
  sign-in's authorization code exchange;
* the MCP server manager, where an ``oauth2`` or ``oauth_client_credentials``
  AuthConfig is saved;
* the meeting assistant's MCP server loader, for the refresh and
  client-credentials requests it sends when it connects to a server.

:func:`validate_token_url` decides whether a URL may be sent a token request:
``https://``, no user name or password, at most :data:`MAX_TOKEN_URL_LENGTH`
characters, and a host that resolves, now, to public internet unicast
addresses only. It is called where the URL is stored and again just before each
request. A host that cannot be resolved at that moment is refused with
:class:`TokenUrlUnresolvedError`, whose text (:data:`TOKEN_URL_UNRESOLVED`) asks
the caller to try again; every other refusal is a :class:`TokenUrlError` with
:data:`TOKEN_URL_HELP`. :func:`token_refusal_message` is the fixed text a refusal is reported
in. The request itself is sent with :func:`lma_token_endpoint.session.token_session`,
which checks the address the connection is actually made to; that module needs
``requests``, which this one does not, so a function that only checks URLs
imports this module alone.

This module imports the standard library only, so a function that only checks
URLs needs nothing bundled.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any, Set
from urllib.parse import urlsplit

#: The longest token endpoint URL accepted.
MAX_TOKEN_URL_LENGTH = 2048
TOKEN_URL_HELP = (
    "tokenUrl must be an https:// URL with no user name or password, whose host resolves "  # nosec B105 - message text
    "to public internet addresses only"
)
TOKEN_URL_UNRESOLVED = (
    "The token URL's host could not be resolved; check the host name, or try again"  # nosec B105 - message text
)

# What the caller is told when the token request does not give a token. Fixed
# texts: the token endpoint's own answer is never passed on, except for the
# error code RFC 6749 section 5.2 defines, when it is one of these.
TOKEN_REQUEST_UNREACHABLE = "The token endpoint could not be reached"  # nosec B105 - message text
TOKEN_ANSWER_WITHOUT_TOKEN = "The token endpoint's answer held no access token"  # nosec B105 - message text
OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
    }
)

# An http(s) URL with no whitespace or control character in it.
_HTTP_ENDPOINT_PATTERN = re.compile(r"https?://[^\s\x00-\x1f\x7f]+")


class TokenUrlError(ValueError):
    """A token URL the backend may not send a token request to. Its text is TOKEN_URL_HELP."""

    def __init__(self, message: str = TOKEN_URL_HELP) -> None:
        super().__init__(message)


class TokenUrlUnresolvedError(TokenUrlError):
    """A well-formed token URL whose host could not be resolved. Its text is TOKEN_URL_UNRESOLVED."""

    def __init__(self) -> None:
        super().__init__(TOKEN_URL_UNRESOLVED)


def _addresses_of(host: str, port: int) -> Set[str]:
    """Every address ``host`` resolves to now.

    getaddrinfo takes no timeout of its own; the resolver's, and the calling
    function's Lambda timeout, bound it.
    """
    return {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}


def _is_public(address: str) -> bool:
    """Whether an address is a public internet unicast address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def validate_token_url(token_url: Any) -> str:
    """Return ``token_url`` unchanged if the backend may send a token request to it.

    TokenUrlError otherwise. The URL is https, names no user name or password,
    and its host resolves, now, to public internet addresses only. A host that
    cannot be resolved raises TokenUrlUnresolvedError, a TokenUrlError.
    """
    if (
        not isinstance(token_url, str)
        or len(token_url) > MAX_TOKEN_URL_LENGTH
        or not _HTTP_ENDPOINT_PATTERN.fullmatch(token_url)
    ):
        raise TokenUrlError()
    parts = urlsplit(token_url)
    try:
        port = parts.port or 443
    except ValueError as exc:
        raise TokenUrlError() from exc
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise TokenUrlError()
    try:
        addresses = _addresses_of(parts.hostname, port)
    except UnicodeError as exc:
        # A host name that cannot be encoded is malformed, not unresolved.
        raise TokenUrlError() from exc
    except OSError as exc:
        raise TokenUrlUnresolvedError() from exc
    if not addresses:
        raise TokenUrlUnresolvedError()
    if not all(_is_public(address) for address in addresses):
        raise TokenUrlError()
    return token_url


def token_refusal_message(response: Any) -> str:
    """What the caller is told of a token endpoint's refusal: its status, and a standard error code."""
    message = f"The token endpoint refused the request (HTTP {response.status_code})"
    try:
        code = response.json().get("error")
    except Exception:  # pylint: disable=broad-except
        code = None
    if isinstance(code, str) and code in OAUTH_ERROR_CODES:
        message += f": {code}"
    return message
