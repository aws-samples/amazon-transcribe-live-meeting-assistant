"""Call AWS Context as the signed-in LMA user.

AWS Context scopes every request to the identity that signs it. A Lambda
function's own role carries no end user, so knowledge base content with
document ACLs would return nothing. To act for the user, the meeting assistant
federates the user's Cognito ID token into a dedicated role:

* The user pool is registered as an IAM OIDC provider with trusted identity
  propagation (TIP) turned on: Subject ``sub``, Subject type ``user``, and the
  ``email`` claim mapped as the ``email`` runtime claim, which Managed Knowledge
  Base ACLs match. (CloudFormation's ``AWS::IAM::OIDCProvider`` has no TIP
  property yet, so this needs a custom resource calling
  ``UpdateOpenIDConnectProvider``.)
* The role trusts only that provider, with ``aud`` equal to the web client id,
  and allows only the retrieval actions on the configured Agent Contexts.
* STS verifies the token; this module reads no claim for any decision.

The ID token is needed because ``AssumeRoleWithWebIdentity`` checks ``aud``,
which Cognito access tokens do not carry.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import boto3

# The shortest session STS allows; one meeting-assistant answer fits well inside it.
SESSION_SECONDS = 900

_UNSAFE = re.compile(r"[^\w+=,.@-]")


def _session_name(label: str) -> str:
    """A session name from an opaque label (the user's `sub`), never an address."""
    return ("lma-" + _UNSAFE.sub("-", label or "user"))[:64]


def user_credentials(id_token: str, role_arn: str, *, label: str = "", sts: Any | None = None) -> dict:
    """Short-lived credentials whose session carries the user's identity."""
    if not id_token:
        raise PermissionError("no ID token for the signed-in user")
    sts = sts or boto3.client("sts")
    response = sts.assume_role_with_web_identity(
        RoleArn=role_arn,
        RoleSessionName=_session_name(label),
        WebIdentityToken=id_token,
        DurationSeconds=SESSION_SECONDS,
    )
    return response["Credentials"]


def context_client_for_user(
    id_token: str,
    role_arn: str,
    region: str,
    *,
    label: str = "",
    sts: Any | None = None,
    session_factory: Callable[..., Any] = boto3.session.Session,
) -> Any:
    """An AWS Context client that signs as the user."""
    creds = user_credentials(id_token, role_arn, label=label, sts=sts)
    session = session_factory(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )
    return session.client("context")
