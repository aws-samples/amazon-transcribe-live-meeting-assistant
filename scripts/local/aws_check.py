#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The AWS check ``./lma-local up`` runs before it starts a local deployment.

A local deployment's AI features use Amazon Bedrock with the user's own AWS
credentials (``docs/local-deployment.md``). This check runs in a one-off
container of the server's image, with the credentials the server would get,
and passes only when:

1. credentials resolve: keys in the environment, or a profile in the mounted
   ``~/.aws``, including IAM Identity Center (SSO) and role profiles; and
2. each model the shipped configuration uses (``default_models()``) answers an
   Amazon Bedrock ``Converse`` request of at most ``PROBE_MAX_TOKENS`` output
   tokens in the Region.

It sends nothing but those requests and the credential lookups botocore makes
to resolve a profile: the calls go through ``aws_guard`` with Amazon Bedrock as
the only AWS service, so any other call is refused before it is signed. Each
failure is reported with what to do about it, and the exit status is non-zero.

    python3 scripts/local/aws_check.py [--region us-east-1] [--model <id> ...]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_guard  # noqa: E402

SETTING_DEFAULTS = (
    HERE.parents[1]
    / "lma-ai-stack"
    / "source"
    / "lambda_layers"
    / "configuration_layer"
    / "lma_config"
    / "setting_defaults.json"
)
#: The Language models settings the features a local deployment turns on use:
#: the summary (and speaker naming), and the meeting assistant (and live
#: guidance and whiteboards, which use it unless given a model of their own).
MODEL_SETTINGS = ("summaryModelId", "meetingAssistModelId")
#: What the credentials are checked with: one model call per model, as small
#: as a call can be.
PROBE_MESSAGE = "Reply with the word OK."
PROBE_MAX_TOKENS = 4

#: Error codes meaning the credentials themselves were refused.
CREDENTIAL_CODES = frozenset(
    {
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidClientTokenId",
        "UnrecognizedClientException",
        "InvalidSignatureException",
        "SignatureDoesNotMatch",
        "IncompleteSignature",
    }
)


class CheckFailed(Exception):
    """The check did not pass; the message says what to do."""


def default_models(path: Path = SETTING_DEFAULTS) -> list:
    """The shipped model ids of ``MODEL_SETTINGS``, without repeats."""
    defaults = json.loads(path.read_text(encoding="utf-8"))["language_models"]
    models: list = []
    for name in MODEL_SETTINGS:
        model = str((defaults.get(name) or {}).get("default") or "").strip()
        if model and model not in models:
            models.append(model)
    return models


def profile_hint(environ=os.environ) -> str:
    profile = (environ.get("AWS_PROFILE") or "").strip()
    return f" --profile {profile}" if profile else ""


#: botocore's errors for an IAM Identity Center sign-in that is missing or expired.
SSO_ERRORS = (
    "SSOError",
    "SSOTokenLoadError",
    "UnauthorizedSSOTokenError",
    "TokenRetrievalError",
    "PendingAuthorizationExpiredError",
)


def _botocore_errors(names: Iterable[str]) -> tuple:
    from botocore import exceptions  # noqa: PLC0415

    return tuple(getattr(exceptions, n) for n in names if hasattr(exceptions, n))


def is_resolution_error(error: Exception) -> bool:
    """Whether ``error`` is botocore failing to resolve or refresh credentials."""
    return isinstance(
        error,
        _botocore_errors(
            (*SSO_ERRORS, "NoCredentialsError", "ProfileNotFound", "CredentialRetrievalError")
        ),
    )


def credentials_failure(error: Exception, environ=os.environ) -> CheckFailed:
    """What to tell the user when credentials do not resolve."""
    from botocore import exceptions  # noqa: PLC0415

    name = type(error).__name__
    if isinstance(error, _botocore_errors(SSO_ERRORS)):
        return CheckFailed(
            "Your AWS IAM Identity Center (SSO) sign-in has expired or was never made. "
            f"Run `aws sso login{profile_hint(environ)}`, then `./lma-local up` again."
        )
    if isinstance(error, exceptions.ProfileNotFound):
        return CheckFailed(
            f"The AWS profile '{environ.get('AWS_PROFILE', '')}' is not in ~/.aws/config "
            "or ~/.aws/credentials. Set AWS_PROFILE to a profile you have, or unset it."
        )
    if isinstance(error, exceptions.NoCredentialsError):
        return CheckFailed(
            "No AWS credentials were found. The local deployment uses Amazon Bedrock with "
            "your credentials: set AWS_PROFILE to a profile in ~/.aws (run "
            "`aws configure sso` or `aws configure` to make one), or export "
            "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN. Credentials "
            "that only this computer can read (an EC2 instance profile, a "
            "credential_process command the container does not have) can be exported "
            'with `eval "$(aws configure export-credentials --format env)"`.'
        )
    return CheckFailed(
        f"Your AWS credentials could not be read ({name}: {error}). Check "
        f"`aws sts get-caller-identity{profile_hint(environ)}` works on this computer."
    )


def model_failure(model: str, region: str, error: Any, environ=os.environ) -> CheckFailed:
    """What to tell the user when a model call is refused."""
    from botocore.exceptions import ClientError, EndpointConnectionError  # noqa: PLC0415

    if isinstance(error, EndpointConnectionError):
        return CheckFailed(
            f"Amazon Bedrock in {region} could not be reached ({error}). Check this "
            "computer's network connection and LMA_LOCAL_AWS_REGION."
        )
    if not isinstance(error, ClientError):
        return CheckFailed(f"The call to {model} in {region} failed: {type(error).__name__}")
    code = error.response.get("Error", {}).get("Code", "")
    message = error.response.get("Error", {}).get("Message", "")
    if code in CREDENTIAL_CODES:
        return CheckFailed(
            f"AWS refused your credentials ({code}): they have expired or are not valid. "
            f"For an IAM Identity Center profile run `aws sso login{profile_hint(environ)}`; "
            "otherwise get new credentials. Then run `./lma-local up` again."
        )
    if code == "AccessDeniedException":
        return CheckFailed(
            f"Your AWS credentials may not invoke {model} in {region} ({message}). Allow "
            "bedrock:InvokeModel and bedrock:InvokeModelWithResponseStream on the model and "
            "its inference profile for your role, and make sure the model is available to "
            "your account in the Amazon Bedrock console (Model access), or set "
            "LMA_LOCAL_AWS_REGION to a Region where it is."
        )
    if code in ("ResourceNotFoundException", "ValidationException"):
        return CheckFailed(
            f"{model} cannot be used in {region} ({code}: {message}). Set "
            "LMA_LOCAL_AWS_REGION to a Region that offers it."
        )
    if code in ("ThrottlingException", "ServiceUnavailableException"):
        return CheckFailed(
            f"Amazon Bedrock is busy in {region} ({code}). Try `./lma-local up` again in a minute."
        )
    return CheckFailed(f"The call to {model} in {region} failed ({code}: {message}).")


def check(
    region: str,
    models: Iterable[str],
    *,
    session_factory: Callable[..., Any] | None = None,
    environ=os.environ,
    out: Callable[[str], None] = print,
) -> list:
    """Raise ``CheckFailed`` unless credentials resolve and every model answers.

    Returns the models checked.
    """
    import boto3  # noqa: PLC0415
    from botocore.config import Config  # noqa: PLC0415

    session = (session_factory or boto3.Session)(region_name=region)
    try:
        credentials = session.get_credentials()
        frozen = credentials.get_frozen_credentials() if credentials is not None else None
    except Exception as error:  # noqa: BLE001 - every resolution failure is reported
        raise credentials_failure(error, environ) from None
    if frozen is None or not frozen.access_key:
        from botocore.exceptions import NoCredentialsError  # noqa: PLC0415

        raise credentials_failure(NoCredentialsError(), environ)
    source = getattr(credentials, "method", "") or "unknown"
    out(f"AWS credentials found ({source}).")
    client = session.client(
        "bedrock-runtime",
        config=Config(connect_timeout=5, read_timeout=60, retries={"total_max_attempts": 2}),
    )
    checked = []
    for model in models:
        try:
            client.converse(
                modelId=model,
                messages=[{"role": "user", "content": [{"text": PROBE_MESSAGE}]}],
                inferenceConfig={"maxTokens": PROBE_MAX_TOKENS},
            )
        except Exception as error:  # noqa: BLE001 - reported with what to do
            # Refreshing credentials (an SSO token, a role session) can fail at
            # the first request rather than when they were resolved.
            if is_resolution_error(error):
                raise credentials_failure(error, environ) from None
            raise model_failure(model, region, error, environ) from None
        out(f"Amazon Bedrock answered with {model} in {region}.")
        checked.append(model)
    return checked


def main(argv=None, environ=os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--region",
        default=environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION") or "us-east-1",
    )
    parser.add_argument(
        "--model", action="append", help="a model id to check (default: the shipped models)"
    )
    args = parser.parse_args(argv)
    # Only Amazon Bedrock, and the credential lookups it needs, may reach AWS.
    aws_guard.install(
        local_endpoints={}, handlers={}, real_services=aws_guard.AI_SERVICES, region=args.region
    )
    try:
        check(args.region, args.model or default_models(), environ=environ)
    except CheckFailed as failed:
        print(f"lma-local: {failed}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
