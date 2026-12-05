#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
OAuth Manager Lambda Function
Handles OAuth 2.1 initialization and callback for MCP servers
Supports PKCE with automatic fallback to OAuth 2.0

The callback writes to the account-wide MCP servers table -- it updates the
credential on an existing row and creates the row when OAuth is configured
before installation -- so it is subject to the same two authorization layers as
the MCPServerManager function:
  1. The AppSync schema pins both mutations to the "Admin" Cognito group
     (`@aws_cognito_user_pools(cognito_groups: ["Admin"])`)
  2. This handler re-checks the caller's `cognito:groups` claim, so the resolver
     directive is never the only control

A completed sign-in is recorded as an Admin change with lma_admin_audit, as the
MCPServerManager function records its changes: see _audit.

Log lines follow the same rule as the audit entries: they hold names, outcomes,
counts and error classes, and never an endpoint URL, a token, the authorization
code, a PKCE value, the state, a client id or secret, or a provider's response
body. A server id or name is logged through _ref, which gives a URL-valued one
as a digest. test_oauth_manager checks every log call in this file.
"""

import base64
import ipaddress
import json
import logging
import os
import re
import socket
import time
import traceback
import uuid
from datetime import datetime
from typing import Any, Dict, Set
from urllib.parse import urlencode, urlsplit

import boto3

# The configuration layer: who made each change (see _audit).
import lma_admin_audit  # pylint: disable=import-error
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Initialize AWS clients
dynamodb = boto3.resource("dynamodb")
kms = boto3.client("kms")

# Environment variables
OAUTH_STATE_TABLE = os.environ.get("OAUTH_STATE_TABLE", "")
MCP_SERVERS_TABLE = os.environ.get("MCP_SERVERS_TABLE", "")
KMS_KEY_ID = os.environ.get("KMS_KEY_ID", "")
OAUTH_CALLBACK_URL = os.environ.get("OAUTH_CALLBACK_URL", "")
ACCOUNT_ID = os.environ.get("AWS_ACCOUNT_ID", "")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
# The meetings table, which keeps an audit entry of each completed sign-in
# (admaudit#), expiring with the meeting records.
EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
MEETING_RECORD_EXPIRATION_DAYS = float(os.environ.get("MEETING_RECORD_EXPIRATION_IN_DAYS", "90"))

#: The action a completed OAuth sign-in is recorded as.
AUDIT_ACTION = "mcp_server.oauth_sign_in"

# Both fields write to the account-wide MCP servers table, so both are
# administrator operations. Kept in step with mcp_server_manager.ADMIN_ONLY_FIELDS.
ADMIN_ONLY_FIELDS = frozenset({"initOAuthFlow", "handleOAuthCallback"})

# Mirrors MAX_SERVERS_PER_ACCOUNT in mcp_server_manager/index.py: the callback can
# create a server row, so it honours the same per-account limit.
MAX_SERVERS_PER_ACCOUNT = 5

# A server identifier is either a registry name (a dotted name, optionally with a
# single namespace separator, as published by the MCP registry) or the server's
# own http(s) endpoint, which the UI falls back to when a registry name is not
# known. Invariant: a stored identifier is drawn from letters, digits, '.', '_',
# '-' and at most one '/', or is a whitespace-free http(s) URL.
SERVER_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)?")
# Kept identical to the copy in mcp_server_manager/index.py, which a test asserts.
HTTP_ENDPOINT_PATTERN = re.compile(r"https?://[^\s\x00-\x1f\x7f]+")

# Same bound as MAX_PACKAGE_SPECIFIER_LENGTH in mcp_server_manager/index.py, since
# a server identifier is stored in the same NpmPackage field.
MAX_SERVER_ID_LENGTH = 214

SERVER_ID_HELP = (
    "A server identifier is a published registry name (letters, digits, '.', '_', "
    "'-' and at most one '/') or the server's http(s) endpoint URL."
)


class ForbiddenError(Exception):
    """Raised when the caller is not authorized."""


class ValidationError(Exception):
    """Raised when input validation fails."""


def _get_caller_identity(event: Dict[str, Any]) -> Dict[str, Any]:
    """Extract the caller's Cognito groups / username from the AppSync event.

    `cognito:groups` arrives as a list from the Cognito user-pool authorizer and
    as a comma-joined string from some token shapes, so both are normalized.
    """
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or identity.get("groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    elif not isinstance(groups, (list, tuple)):
        groups = []
    username = claims.get("cognito:username") or identity.get("username") or claims.get("sub") or ""
    return {
        "username": username,
        "groups": list(groups),
        "is_admin": ADMIN_GROUP in groups,
    }


def _require_admin(caller: Dict[str, Any]) -> None:
    """Re-check the caller's group membership inside the function.

    Keeps the schema directive from being the only place the constraint exists.
    """
    if not caller["is_admin"]:
        logger.warning(
            "Caller '%s' is not a member of the %s group (groups=%s)",
            caller["username"],
            ADMIN_GROUP,
            caller["groups"],
        )
        raise ForbiddenError(f"Only members of the {ADMIN_GROUP} group can manage MCP servers")


def validate_server_id(server_id: Any) -> str:
    """Return `server_id` unchanged if it is an accepted identifier, else raise.

    The callback can create a server row keyed on this value, and the row's
    NpmPackage field holds it too, so it is checked before anything is stored.
    Values are rejected rather than rewritten.
    """
    if not isinstance(server_id, str) or not server_id:
        raise ValidationError(f"serverId is required. {SERVER_ID_HELP}")
    if len(server_id) > MAX_SERVER_ID_LENGTH:
        raise ValidationError(f"serverId must be {MAX_SERVER_ID_LENGTH} characters or fewer.")
    if SERVER_ID_PATTERN.fullmatch(server_id) or HTTP_ENDPOINT_PATTERN.fullmatch(server_id):
        return server_id
    raise ValidationError(f"serverId '{server_id}' is not an accepted identifier. {SERVER_ID_HELP}")


def validate_server_url(server_url: Any) -> str:
    """Return `server_url` unchanged if it is an accepted endpoint, else raise."""
    if (
        not isinstance(server_url, str)
        or len(server_url) > MAX_SERVER_ID_LENGTH
        or not HTTP_ENDPOINT_PATTERN.fullmatch(server_url)
    ):
        raise ValidationError(
            "serverUrl must be an http:// or https:// URL with no spaces and at most "
            f"{MAX_SERVER_ID_LENGTH} characters"
        )
    return server_url


#: The longest token endpoint URL accepted.
MAX_TOKEN_URL_LENGTH = 2048
TOKEN_URL_HELP = (
    "tokenUrl must be an https:// URL with no user name or password, whose host resolves "
    "to public internet addresses only"
)

# What the caller is told when the token request does not give a token. Fixed
# texts: the token endpoint's own answer is never passed on, except for the
# error code RFC 6749 section 5.2 defines, when it is one of these.
TOKEN_REQUEST_UNREACHABLE = "The token endpoint could not be reached"
TOKEN_ANSWER_WITHOUT_TOKEN = "The token endpoint's answer held no access token"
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
INIT_FAILED_MESSAGE = "The OAuth sign-in could not be started"
CALLBACK_FAILED_MESSAGE = "The OAuth sign-in could not be completed"


def _addresses_of(host: str, port: int) -> Set[str]:
    """Every address ``host`` resolves to now.

    getaddrinfo takes no timeout of its own; the resolver's, and the function's
    30-second Lambda timeout, bound it.
    """
    return {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}


def _is_public(address: str) -> bool:
    """Whether an address is a public internet unicast address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def validate_token_url(token_url: Any) -> str:
    """Return ``token_url`` unchanged if the backend may send a token request to it, else raise.

    The URL is https, names no user name or password, and its host resolves,
    now, to public internet addresses only. It is checked when a sign-in
    starts and again just before the token request, which follows no redirect.
    """
    if (
        not isinstance(token_url, str)
        or len(token_url) > MAX_TOKEN_URL_LENGTH
        or not HTTP_ENDPOINT_PATTERN.fullmatch(token_url)
    ):
        raise ValidationError(TOKEN_URL_HELP)
    parts = urlsplit(token_url)
    try:
        port = parts.port or 443
    except ValueError as exc:
        raise ValidationError(TOKEN_URL_HELP) from exc
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValidationError(TOKEN_URL_HELP)
    try:
        addresses = _addresses_of(parts.hostname, port)
    except (OSError, UnicodeError) as exc:
        raise ValidationError(TOKEN_URL_HELP) from exc
    if not addresses or not all(_is_public(address) for address in addresses):
        raise ValidationError(TOKEN_URL_HELP)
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


class PublicPeerHTTPSConnection(HTTPSConnection):
    """An HTTPS connection that sends nothing unless the address it connected to is public.

    validate_token_url checks what the host resolves to before the request;
    this checks the address the socket is actually connected to, before the TLS
    handshake, so a host that resolves differently between the two is refused.
    """

    def _new_conn(self):
        sock = super()._new_conn()
        try:
            peer = sock.getpeername()[0]
        except OSError:
            peer = ""
        if not peer or not _is_public(peer):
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


def _token_session() -> requests.Session:
    """The session token requests are sent with: https only, to public peers, with no proxy."""
    session = requests.Session()
    # A proxy from the environment would be the peer instead of the endpoint.
    session.trust_env = False
    session.mount("https://", PublicPeerAdapter())
    return session


TOKEN_SESSION = _token_session()


SERVER_LIMIT_MESSAGE = (
    f"Maximum {MAX_SERVERS_PER_ACCOUNT} servers allowed per account. "
    "Please uninstall a server first."
)


def _at_server_limit(servers_table: Any, account_id: str) -> bool:
    """Whether the account already holds the maximum number of MCP servers."""
    response = servers_table.query(
        KeyConditionExpression="AccountId = :accountId",
        ExpressionAttributeValues={":accountId": account_id},
    )
    return len(response.get("Items", [])) >= MAX_SERVERS_PER_ACCOUNT


def _actor(event: Dict[str, Any]) -> str:
    """Who made the request, as the configuration store names a revision's author.

    The same identity mcp_server_manager records: the email address, else the
    Cognito username, else the subject, read from the AppSync identity block
    and never from the request's arguments.
    """
    return lma_admin_audit.actor_of(event)


def _audit(
    event: Dict[str, Any],
    server_id: str,
    *,
    name: Any,
    created: bool,
    started_by: Any,
) -> None:
    """Log, and keep as an audit entry, a sign-in once its credentials are stored.

    Records who completed it, which server, whether the callback created the
    server's row, and who started the sign-in (from the state row this function
    wrote at initOAuthFlow, never from the request). Never a token, the
    authorization code, the PKCE values, the state, the client id or secret, or
    the authorization, token or server URLs. Never raises.
    """
    details: Dict[str, Any] = {"AuthType": "oauth2", "Created": created}
    if name:
        details["Name"] = lma_admin_audit.reference(name)
    if started_by:
        details["StartedBy"] = str(started_by)
    lma_admin_audit.record(
        AUDIT_ACTION,
        lma_admin_audit.reference(server_id),
        _actor(event),
        details=details,
        table=EVENT_SOURCING_TABLE,
        expiration_days=MEETING_RECORD_EXPIRATION_DAYS,
    )


def _ref(value: Any) -> str:
    """A server id or name as a log line names it: lma_admin_audit.reference.

    The audit entries name a server the same way, so a log line and an entry for
    one server can be matched without either holding a URL.
    """
    return lma_admin_audit.reference(value)


def _error_class(exc: BaseException) -> str:
    """An exception as a log line names it: its class, never its message.

    A message can quote the request or the endpoint it was sent to.
    """
    return type(exc).__name__


def _frames(exc: BaseException) -> str:
    """Where an exception was raised: files, lines and source, without its message."""
    return "".join(traceback.format_tb(exc.__traceback__))


def encrypt_token(token: str) -> str:
    """Encrypt token using KMS"""
    try:
        response = kms.encrypt(KeyId=KMS_KEY_ID, Plaintext=token.encode("utf-8"))
        return base64.b64encode(response["CiphertextBlob"]).decode("utf-8")
    except Exception as e:
        logger.error("Token encryption failed (%s)", _error_class(e))
        raise


def init_oauth_flow(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Initialize OAuth 2.1 flow with PKCE

    Args:
        event: GraphQL resolver event with input containing:
            - serverId: MCP server identifier
            - provider: OAuth provider name
            - clientId: OAuth client ID
            - authorizationUrl: OAuth authorization endpoint
            - tokenUrl: OAuth token endpoint
            - scopes: List of OAuth scopes
            - codeChallenge: PKCE code challenge from frontend

    Returns:
        {
            'authorizationUrl': str,
            'state': str
        }
    """
    try:
        # Extract input from GraphQL resolver event. Only the server's reference,
        # the provider's name and the request's shape are logged (see the module
        # docstring).
        input_data = event.get("arguments", {}).get("input", {})
        logger.info(
            "Init OAuth flow request: server=%s name=%s provider=%s scopes=%s pkce=%s serverUrl=%s",
            _ref(input_data.get("serverId")),
            _ref(input_data.get("serverName")),
            _ref(input_data.get("provider")),
            len(input_data.get("scopes") or []),
            bool(input_data.get("codeChallenge")),
            bool(input_data.get("serverUrl")),
        )

        server_id = input_data.get("serverId")
        provider = input_data.get("provider")
        client_id = input_data.get("clientId")
        authorization_url = input_data.get("authorizationUrl")
        token_url = input_data.get("tokenUrl")
        scopes = input_data.get("scopes", [])
        code_challenge = input_data.get("codeChallenge")
        server_url = input_data.get("serverUrl")
        server_name = input_data.get("serverName")

        if not all([server_id, client_id, authorization_url, token_url]):
            return {"success": False, "error": "Missing required fields"}

        # The callback can turn these values into a server row, so they are
        # checked here as well as there: the flow does not start with an
        # identifier that could not be stored.
        try:
            server_id = validate_server_id(server_id)
            if server_url:
                server_url = validate_server_url(server_url)
            # The callback sends the token request to this URL from the backend.
            token_url = validate_token_url(token_url)
        except ValidationError as exc:
            # The message can quote the value it rejects, so it is returned to the
            # caller and not logged.
            logger.warning("Rejected OAuth flow request (%s)", _error_class(exc))
            return {"success": False, "error": str(exc)}

        # The per-account limit is checked here, before the user is sent to the
        # provider, as well as at the callback: the callback is what creates the
        # server row, and refusing at that point would mean the whole consent
        # flow had to be repeated. Configuring credentials for a server that is
        # already installed does not consume a slot.
        if MCP_SERVERS_TABLE:
            servers_table = dynamodb.Table(MCP_SERVERS_TABLE)
            already_installed = servers_table.get_item(
                Key={"AccountId": ACCOUNT_ID, "ServerId": server_id}
            )
            if "Item" not in already_installed and _at_server_limit(servers_table, ACCOUNT_ID):
                logger.warning(
                    "Account %s is at the %s server limit; not starting OAuth for %s",
                    ACCOUNT_ID,
                    MAX_SERVERS_PER_ACCOUNT,
                    _ref(server_id),
                )
                return {"success": False, "error": SERVER_LIMIT_MESSAGE}

        # Generate state for CSRF protection
        state = str(uuid.uuid4())

        # Store state in DynamoDB with TTL (10 minutes)
        state_table = dynamodb.Table(OAUTH_STATE_TABLE)
        state_item = {
            "State": state,
            "ServerId": server_id,
            "AccountId": ACCOUNT_ID,
            "Provider": provider,
            "ClientId": client_id,
            "TokenUrl": token_url,
            "CodeChallenge": code_challenge,
            # Who started the sign-in, from the verified identity; the callback
            # records it with the completed sign-in.
            "InitiatedBy": _actor(event),
            "CreatedAt": datetime.utcnow().isoformat(),
            "ExpiresAt": int(time.time()) + 600,  # 10 minutes TTL
        }
        if server_url:
            state_item["ServerUrl"] = server_url
        if server_name:
            state_item["ServerName"] = server_name
        state_table.put_item(Item=state_item)

        # Build authorization URL with PKCE
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": OAUTH_CALLBACK_URL,
            "state": state,
            "scope": " ".join(scopes) if scopes else "",
        }

        # Add PKCE parameters (OAuth 2.1)
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"

        # Build URL
        query_string = urlencode(params)
        full_auth_url = f"{authorization_url}?{query_string}"

        logger.info("OAuth flow initialized for server %s", _ref(server_id))

        return {"authorizationUrl": full_auth_url, "state": state}

    except Exception as e:
        logger.error("Error initializing OAuth flow (%s)\n%s", _error_class(e), _frames(e))
        return {"success": False, "error": INIT_FAILED_MESSAGE}


def handle_oauth_callback(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Handle OAuth callback and exchange code for tokens

    Args:
        event: GraphQL resolver event with input containing:
            - code: Authorization code from provider
            - state: State parameter for CSRF protection
            - codeVerifier: PKCE code verifier from frontend

    Returns:
        {
            'success': bool,
            'serverId': str
        }
    """
    try:
        logger.info("OAuth callback request")

        # Extract input
        input_data = event.get("arguments", {}).get("input", {})

        code = input_data.get("code")
        state = input_data.get("state")
        code_verifier = input_data.get("codeVerifier")

        if not all([code, state]):
            return {"success": False, "error": "Missing required fields"}

        # Verify state and get stored data
        state_table = dynamodb.Table(OAUTH_STATE_TABLE)
        response = state_table.get_item(Key={"State": state})

        if "Item" not in response:
            return {"success": False, "error": "Invalid or expired state"}

        state_data = response["Item"]
        server_id = state_data["ServerId"]
        account_id = state_data["AccountId"]
        client_id = state_data["ClientId"]
        token_url = state_data["TokenUrl"]
        code_challenge = state_data.get("CodeChallenge")

        # Exchange code for tokens
        token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": OAUTH_CALLBACK_URL,
            "client_id": client_id,
        }

        # Add PKCE code_verifier if we used code_challenge
        if code_challenge and code_verifier:
            token_data["code_verifier"] = code_verifier

        # The URL was checked when the sign-in started; its host is resolved
        # again here, just before the request, as it may have changed since.
        try:
            token_url = validate_token_url(token_url)
        except ValidationError as exc:
            logger.warning("Refused the stored token endpoint (%s)", _error_class(exc))
            state_table.delete_item(Key={"State": state})
            return {"success": False, "error": TOKEN_URL_HELP}

        # Request tokens. TOKEN_SESSION checks the address the connection is
        # actually made to before anything is sent (PublicPeerHTTPSConnection),
        # so a host that resolves differently from the check above is refused.
        # No redirect is followed: a redirect is answered as the refusal it is.
        try:
            token_response = TOKEN_SESSION.post(
                token_url,
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=(5, 30),
                allow_redirects=False,
            )

            if token_response.status_code != 200:
                error_msg = token_response.text
                # The status only: the provider's response body is not logged.
                logger.error("Token exchange failed with HTTP %s", token_response.status_code)

                # Check if PKCE not supported, retry without it
                if code_verifier and "invalid_request" in error_msg.lower():
                    logger.info("PKCE not supported, retrying without code_verifier")
                    del token_data["code_verifier"]
                    token_response = TOKEN_SESSION.post(
                        token_url,
                        data=token_data,
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                        timeout=(5, 30),
                        allow_redirects=False,
                    )

                    if token_response.status_code != 200:
                        return {"success": False, "error": token_refusal_message(token_response)}
                else:
                    return {"success": False, "error": token_refusal_message(token_response)}

            try:
                tokens = token_response.json()
            except ValueError:
                tokens = None

        except Exception as e:
            logger.error("Token request failed (%s)", _error_class(e))
            return {"success": False, "error": TOKEN_REQUEST_UNREACHABLE}

        if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str):
            logger.error("The token endpoint's answer held no access token")
            return {"success": False, "error": TOKEN_ANSWER_WITHOUT_TOKEN}

        # Encrypt tokens
        encrypted_access = encrypt_token(tokens["access_token"])
        encrypted_refresh = encrypt_token(tokens.get("refresh_token", ""))

        # Calculate expiration
        expires_at = int(time.time()) + tokens.get("expires_in", 3600)

        # Get or create server config
        servers_table = dynamodb.Table(MCP_SERVERS_TABLE)
        server_response = servers_table.get_item(
            Key={"AccountId": account_id, "ServerId": server_id}
        )

        # Build OAuth config
        auth_config = {
            "authType": "oauth2",
            "oauth": {
                "provider": state_data["Provider"],
                "clientId": client_id,
                "tokenUrl": token_url,
                "accessToken": encrypted_access,
                "refreshToken": encrypted_refresh,
                "expiresAt": expires_at,
                "tokenType": tokens.get("token_type", "Bearer"),
                "lastRefreshed": datetime.utcnow().isoformat(),
            },
        }

        who = _actor(event)
        if "Item" in server_response:
            # Server exists - update auth config
            logger.info("Updating existing server %s with OAuth tokens", _ref(server_id))
            servers_table.update_item(
                Key={"AccountId": account_id, "ServerId": server_id},
                # An imported server waits for its credentials until now
                # (mcp_server_manager's library import).
                UpdateExpression=(
                    "SET AuthConfig = :config, UpdatedAt = :updated, UpdatedBy = :updatedBy "
                    "REMOVE CredentialsRequired, RequiredAuthType, ImportedAuth"
                ),
                ExpressionAttributeValues={
                    ":config": json.dumps(auth_config),
                    ":updated": datetime.utcnow().isoformat(),
                    ":updatedBy": who,
                },
            )
            _audit(
                event,
                server_id,
                name=server_response["Item"].get("Name"),
                created=False,
                started_by=state_data.get("InitiatedBy"),
            )
        else:
            # Server doesn't exist - create it with OAuth config
            # This happens when OAuth is done before installation. The row is
            # account-wide, so it goes through the same checks as an install:
            # the identifier is validated and the per-account limit applies.
            try:
                server_id = validate_server_id(server_id)
                if "ServerUrl" in state_data:
                    state_data["ServerUrl"] = validate_server_url(state_data["ServerUrl"])
            except ValidationError as exc:
                logger.warning(
                    "Rejected OAuth server entry for %s (%s)", _ref(server_id), _error_class(exc)
                )
                # The flow is over, so the state row is no longer needed; it would
                # otherwise sit there until its TTL.
                state_table.delete_item(Key={"State": state})
                return {"success": False, "error": str(exc)}

            if _at_server_limit(servers_table, account_id):
                logger.warning(
                    "Account %s is at the %s server limit; not creating %s",
                    account_id,
                    MAX_SERVERS_PER_ACCOUNT,
                    _ref(server_id),
                )
                state_table.delete_item(Key={"State": state})
                return {"success": False, "error": SERVER_LIMIT_MESSAGE}

            logger.info("Creating new server entry %s with OAuth tokens", _ref(server_id))
            now = datetime.utcnow().isoformat() + "Z"

            server_item = {
                "AccountId": account_id,
                "ServerId": server_id,
                "Name": state_data.get("ServerName", server_id),
                "NpmPackage": server_id,  # Required by GraphQL schema
                "PackageType": "streamable-http",  # OAuth servers are typically HTTP
                "Version": "latest",
                "Transport": ["streamable-http"],
                "Status": "ACTIVE",  # HTTP servers are immediately active
                "AuthConfig": json.dumps(auth_config),
                "RequiresAuth": True,
                "InstalledAt": now,
                "InstalledBy": who,
                "UpdatedAt": now,
                "UpdatedBy": who,
            }

            # Add ServerUrl if provided
            if "ServerUrl" in state_data:
                server_item["ServerUrl"] = state_data["ServerUrl"]

            servers_table.put_item(Item=server_item)
            _audit(
                event,
                server_id,
                name=server_item["Name"],
                created=True,
                started_by=state_data.get("InitiatedBy"),
            )

        # Clean up state
        state_table.delete_item(Key={"State": state})

        logger.info("OAuth flow completed for server %s", _ref(server_id))

        return {"success": True, "serverId": server_id}

    except Exception as e:
        logger.error("Error handling OAuth callback (%s)\n%s", _error_class(e), _frames(e))
        return {"success": False, "error": CALLBACK_FAILED_MESSAGE}


def handler(event: Dict[str, Any], context: Any) -> Any:
    """
    Main Lambda handler - routes to appropriate function based on field name
    """
    field_name = event.get("info", {}).get("fieldName", "")

    logger.info("OAuth Manager - Field: %s", _ref(field_name))

    if field_name in ADMIN_ONLY_FIELDS:
        try:
            _require_admin(_get_caller_identity(event))
        except ForbiddenError as exc:
            # Surface as an AppSync error so the client sees an authorization failure
            # rather than a generic operation result.
            raise Exception(f"Unauthorized: {exc}") from exc

    if field_name == "initOAuthFlow":
        return init_oauth_flow(event, context)
    elif field_name == "handleOAuthCallback":
        return handle_oauth_callback(event, context)
    else:
        logger.error("Unknown field name: %s", _ref(field_name))
        return {"success": False, "error": f"Unknown operation: {field_name}"}
