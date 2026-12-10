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

The same module holds the destination rule for an MCP server's own endpoint
(the ``ServerUrl`` of a ``streamable-http`` server), which is wider than the
token endpoint's: :func:`validate_server_url_destination` accepts any http(s)
endpoint, including one on a private network, except one whose host is, or
resolves to, a loopback, link-local (which holds the instance metadata
addresses), unspecified or multicast address. It is applied where the URL is
stored and again by the meeting assistant before it connects.

An IPv6 address that carries an IPv4 address (IPv4-mapped ``::ffff:a.b.c.d``,
IPv4-compatible ``::a.b.c.d`` and the NAT64 well-known prefix
``64:ff9b::/96``) is classified by the IPv4 address it carries, under both rules.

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


_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")


def _ip(address: str) -> Any:
    """``address`` as an ip_address; one that carries an IPv4 address, as that IPv4 address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        # :: and ::1 are IPv6's own unspecified and loopback addresses.
        if (ip in _IPV4_COMPATIBLE and int(ip) > 1) or ip in _NAT64_WELL_KNOWN:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def _is_public(address: str) -> bool:
    """Whether an address is a public internet unicast address."""
    ip = _ip(address)
    return ip.is_global and not ip.is_multicast


# The instance metadata service's IPv6 address, which is not in fe80::/10.
_INSTANCE_METADATA_V6 = ipaddress.ip_address("fd00:ec2::254")
# "This network": a connection to an address in it reaches the local host.
_THIS_NETWORK_V4 = ipaddress.ip_network("0.0.0.0/8")


def is_refused_server_address(address: str) -> bool:
    """Whether an MCP server endpoint may not be on ``address``.

    True for a loopback, link-local, unspecified or multicast address, the
    0.0.0.0/8 block and the instance metadata service's IPv6 address.
    """
    ip = _ip(address)
    if isinstance(ip, ipaddress.IPv4Address) and ip in _THIS_NETWORK_V4:
        return True
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip == _INSTANCE_METADATA_V6
    )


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


SERVER_URL_DESTINATION_HELP = (
    "An MCP server endpoint's host may not be, or resolve to, a loopback, link-local, "
    "unspecified or multicast address"
)


class ServerUrlError(ValueError):
    """An MCP server endpoint the backend may not connect to. Its text is SERVER_URL_DESTINATION_HELP."""

    def __init__(self, message: str = SERVER_URL_DESTINATION_HELP) -> None:
        super().__init__(message)


class ServerUrlUnresolvedError(ServerUrlError):
    """An MCP server endpoint whose host could not be resolved."""

    def __init__(self) -> None:
        super().__init__("The MCP server endpoint's host could not be resolved")


def validate_server_url_destination(server_url: Any) -> str:
    """Return ``server_url`` unchanged if its destination is one an MCP server may be on.

    ServerUrlError otherwise: the URL is not http(s) with a host and a valid
    port, or its host is, or resolves now to, an address
    :func:`is_refused_server_address` refuses. A host that cannot be resolved
    raises ServerUrlUnresolvedError, a ServerUrlError; where the URL is stored
    the caller may accept that, since the meeting assistant checks again before
    it connects. The URL's shape and length are the caller's own checks.
    """
    if not isinstance(server_url, str):
        raise ServerUrlError()
    parts = urlsplit(server_url)
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise ServerUrlError() from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ServerUrlError()
    try:
        addresses = _addresses_of(parts.hostname, port)
    except UnicodeError as exc:
        raise ServerUrlError() from exc
    except OSError as exc:
        raise ServerUrlUnresolvedError() from exc
    if not addresses:
        raise ServerUrlUnresolvedError()
    if any(is_refused_server_address(address) for address in addresses):
        raise ServerUrlError()
    return server_url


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
