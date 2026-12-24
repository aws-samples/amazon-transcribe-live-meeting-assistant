#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Create local mode's tables, buckets and secret in a local AWS endpoint.

Every ``AWS::DynamoDB::Table`` the stacks declare is created as
``<prefix>-<LogicalId>`` (keys, attribute definitions, secondary indexes and
time-to-live as in the template; on-demand billing), every bucket of the AI
stack as ``<prefix>-<logicalid>`` plus ``<prefix>-recordings`` for the
recordings bucket (a parameter of the stack), and the secret that signs the
API's pagination tokens. Existing tables, buckets and secrets are left as they
are, so running it twice is harmless.

It refuses to run unless ``AWS_ENDPOINT_URL`` is a loopback endpoint (for
example the AWS Emulator's ``https://127.0.0.1:9297``) and every
``AWS_ENDPOINT_URL_<SERVICE>`` override is one too: it is not a way to create
tables in an AWS account.

    python3 scripts/local/bootstrap_tables.py [--prefix lma-local]
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import templates  # noqa: E402

SERVICES = ("dynamodb", "s3", "secretsmanager")
TOKEN_SECRET_SUFFIX = "api-token-secret"


def endpoint_for(service: str, environ=os.environ) -> str:
    """The endpoint the SDK uses for ``service`` (service-specific variable first)."""
    specific = environ.get(f"AWS_ENDPOINT_URL_{service.upper()}", "").strip()
    return specific or environ.get("AWS_ENDPOINT_URL", "").strip()


def is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith("127.")


def require_local_endpoints(services=SERVICES, environ=os.environ) -> None:
    """Exit unless every AWS call this process makes goes to a loopback endpoint:
    ``AWS_ENDPOINT_URL`` must be set to one (the resolvers the server runs may
    call any service), and every ``AWS_ENDPOINT_URL_<SERVICE>`` override must
    be one too."""
    problems = []
    if not is_loopback_url(environ.get("AWS_ENDPOINT_URL", "").strip()):
        problems.append("AWS_ENDPOINT_URL is not set to a local endpoint")
    for name, value in sorted(environ.items()):
        if name.startswith("AWS_ENDPOINT_URL_") and not is_loopback_url(value.strip()):
            problems.append(f"{name} is not a local endpoint")
    if problems:
        sys.exit(
            "local mode: "
            + "; ".join(problems)
            + ". Start the AWS Emulator and set AWS_ENDPOINT_URL (see docs/local-mode.md)."
        )


def token_secret_name(prefix: str) -> str:
    return f"{prefix}/{TOKEN_SECRET_SUFFIX}"


def recordings_bucket(prefix: str) -> str:
    return f"{prefix}-recordings"


def create_tables(dynamodb, prefix: str, out=print) -> dict:
    """Create each table (``{logical id: local name}``)."""
    names = {}
    existing = set(dynamodb.list_tables().get("TableNames") or [])
    for logical_id, arguments in templates.tables().items():
        name = templates.table_name(prefix, logical_id)
        names[logical_id] = name
        if name in existing:
            out(f"table {name}: exists")
            continue
        arguments = dict(arguments)
        ttl = arguments.pop("_ttl", None)
        dynamodb.create_table(TableName=name, **arguments)
        dynamodb.get_waiter("table_exists").wait(
            TableName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 60}
        )
        if ttl:
            dynamodb.update_time_to_live(
                TableName=name, TimeToLiveSpecification={"Enabled": True, "AttributeName": ttl}
            )
        out(f"table {name}: created")
    return names


def create_buckets(s3, prefix: str, region: str, out=print) -> dict:
    names = {
        logical_id: templates.bucket_name(prefix, logical_id) for logical_id in templates.buckets()
    }
    names["_recordings"] = recordings_bucket(prefix)
    existing = {b["Name"] for b in s3.list_buckets().get("Buckets") or []}
    for name in names.values():
        if name in existing:
            out(f"bucket {name}: exists")
            continue
        if region == "us-east-1":
            s3.create_bucket(Bucket=name)
        else:
            s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": region})
        out(f"bucket {name}: created")
    return names


def create_token_secret(secretsmanager, prefix: str, out=print) -> str:
    import secrets  # noqa: PLC0415

    name = token_secret_name(prefix)
    try:
        arn = secretsmanager.describe_secret(SecretId=name)["ARN"]
        out(f"secret {name}: exists")
        return arn
    except secretsmanager.exceptions.ResourceNotFoundException:
        pass
    arn = secretsmanager.create_secret(Name=name, SecretString=secrets.token_urlsafe(48))["ARN"]
    out(f"secret {name}: created")
    return arn


def bootstrap(prefix: str, session=None, out=print) -> dict:
    import boto3  # noqa: PLC0415

    session = session or boto3.Session()
    region = session.region_name or "us-east-1"
    return {
        "tables": create_tables(session.client("dynamodb"), prefix, out),
        "buckets": create_buckets(session.client("s3"), prefix, region, out),
        "token_secret_arn": create_token_secret(session.client("secretsmanager"), prefix, out),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--prefix", default=templates.DEFAULT_PREFIX)
    args = parser.parse_args(argv)
    require_local_endpoints()
    bootstrap(args.prefix)
    return 0


if __name__ == "__main__":
    sys.exit(main())
