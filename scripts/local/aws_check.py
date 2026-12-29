#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The AWS check ``./lma-local up`` runs before it starts a local deployment.

A local deployment's AI features use Amazon Bedrock with the user's own AWS
credentials, or with an Amazon Bedrock API key (``AWS_BEARER_TOKEN_BEDROCK``)
instead (``docs/local-deployment.md``). This check runs in a one-off container
of the server's image, with what the server would get, and passes only when:

1. there is something to authenticate with: an Amazon Bedrock API key, or
   credentials that resolve (keys in the environment, or a profile in the
   mounted ``~/.aws``, including IAM Identity Center (SSO) and role profiles).
   With a key, Amazon Bedrock uses the key, as botocore does whenever the
   variable is set, and credentials are needed only for Amazon Transcribe
   (``LMA_LOCAL_SPEECH=transcribe``), which does not accept a key; and
2. each model the shipped configuration uses (``default_models()``) answers an
   Amazon Bedrock ``Converse`` request of at most ``PROBE_MAX_TOKENS`` output
   tokens in the Region.

The key is never printed: every message goes through ``aws_guard.redact``.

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


#: The first botocore release that sends ``AWS_BEARER_TOKEN_BEDROCK`` to Amazon
#: Bedrock; an earlier one ignores the variable and looks for credentials.
BEARER_MIN_BOTOCORE = (1, 39, 0)
#: Words of an AccessDeniedException message that mean the key itself was
#: refused (mistyped, expired, or made for another Region).
KEY_REFUSED_WORDS = ("api key", "bearer token")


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


def speech_needs_credentials(environ=os.environ) -> bool:
    """Whether the transcriber streams to Amazon Transcribe, which takes credentials only."""
    return (environ.get("LMA_LOCAL_SPEECH") or "asr").strip().lower() == "transcribe"


def transcribe_needs_credentials() -> CheckFailed:
    return CheckFailed(
        "LMA_LOCAL_SPEECH=transcribe needs AWS credentials: Amazon Transcribe does not "
        "accept an Amazon Bedrock API key, which works for Amazon Bedrock only. Set "
        "AWS_PROFILE or export AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and "
        "AWS_SESSION_TOKEN as well as the key, or use the local speech engine "
        "(LMA_LOCAL_SPEECH=asr, the default)."
    )


def botocore_supports_keys(version: str | None = None) -> bool:
    """Whether this botocore sends ``AWS_BEARER_TOKEN_BEDROCK`` to Amazon Bedrock."""
    if version is None:
        import botocore  # noqa: PLC0415

        version = botocore.__version__
    parts = []
    for part in version.split(".")[:3]:
        digits = "".join(c for c in part if c.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts) >= BEARER_MIN_BOTOCORE


def key_failure(model: str, region: str, error: Any) -> CheckFailed | None:
    """What to tell the user when Amazon Bedrock refuses a call made with the key,
    or None when the refusal is not about authentication."""
    from botocore.exceptions import ClientError  # noqa: PLC0415

    if not isinstance(error, ClientError):
        return None
    code = error.response.get("Error", {}).get("Code", "")
    message = error.response.get("Error", {}).get("Message", "")
    if code != "AccessDeniedException" and code not in CREDENTIAL_CODES:
        return None
    if code in CREDENTIAL_CODES or any(word in message.lower() for word in KEY_REFUSED_WORDS):
        return CheckFailed(
            f"Amazon Bedrock refused your API key ({message}): it has expired, is "
            "mistyped, or was made for another Region. A short-term key works only in the "
            f"Region it was made for (LMA_LOCAL_AWS_REGION is {region}) and for at most "
            "12 hours. Make a new one (see docs/local-deployment.md), export it as "
            "AWS_BEARER_TOKEN_BEDROCK, and run `./lma-local up` again."
        )
    return CheckFailed(
        f"Your Amazon Bedrock API key may not invoke {model} in {region} ({message}). The "
        "identity the key was made for needs bedrock:CallWithBearerToken, and "
        "bedrock:InvokeModel and bedrock:InvokeModelWithResponseStream on the model and its "
        "inference profile; check the model is available to your account in the Amazon "
        "Bedrock console (Model access), or set LMA_LOCAL_AWS_REGION to a Region where it is."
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
    """Raise ``CheckFailed`` unless there is a key or credentials resolve, and
    every model answers.

    Returns the models checked.
    """
    import boto3  # noqa: PLC0415
    from botocore.config import Config  # noqa: PLC0415

    key = aws_guard.bedrock_api_key(environ)
    if key:
        if not botocore_supports_keys():
            raise CheckFailed(
                "This image's botocore does not support Amazon Bedrock API keys (1.39.0 or "
                "later is needed). Rebuild it with `./lma-local up`."
            )
        out(
            "Amazon Bedrock API key found (AWS_BEARER_TOKEN_BEDROCK): Amazon Bedrock is "
            "called with it, not with AWS credentials."
        )
    session = (session_factory or boto3.Session)(region_name=region)
    if not key or speech_needs_credentials(environ):
        try:
            credentials = session.get_credentials()
            frozen = credentials.get_frozen_credentials() if credentials is not None else None
        except Exception as error:  # noqa: BLE001 - every resolution failure is reported
            raise credentials_failure(error, environ) from None
        if frozen is None or not frozen.access_key:
            if key:
                raise transcribe_needs_credentials()
            from botocore.exceptions import NoCredentialsError  # noqa: PLC0415

            raise credentials_failure(NoCredentialsError(), environ)
        source = getattr(credentials, "method", "") or "unknown"
        purpose = " for Amazon Transcribe" if key else ""
        out(f"AWS credentials found ({source}){purpose}.")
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
            if key:
                refused = key_failure(model, region, error)
                if refused is not None:
                    raise refused from None
            elif is_resolution_error(error):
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
        check(
            args.region,
            args.model or default_models(),
            environ=environ,
            out=lambda line: print(aws_guard.redact(line, environ)),
        )
    except CheckFailed as failed:
        print(f"lma-local: {aws_guard.redact(str(failed), environ)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
