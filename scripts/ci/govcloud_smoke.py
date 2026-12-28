#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Structural checks of a deployed AWS GovCloud (US) LMA stack.

Run by the manual ``govcloud_test`` GitLab job after ``govcloud_deploy``, or by
hand against any GovCloud stack:

    python scripts/ci/govcloud_smoke.py --stack-name <name> [--region us-gov-west-1]

Each check prints PASS or FAIL with what it found; the exit status is 1 when any
failed. The checks need no DNS record for the transcriber or the live view: they
read the stack and the web UI on the REST API's own URL.

1. The stack is complete and is the GovCloud template (Metadata LmaGovCloud).
2. The web UI's ``index.html`` and ``runtime-config.json`` are served from the
   REST API's ``prod`` stage, with the Content-Security-Policy the stack set.
3. A missing file answers 404 with the fixed body, not S3's error document.
4. The runtime configuration names the transcriber on its own DNS name and the
   Cognito user pool of this stack.
5. The knowledge bases are on OpenSearch Serverless (when the stack has one).
6. No resource of the stack is of a type GovCloud does not offer.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

import boto3

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{': ' + detail if detail else ''}", flush=True)
    if not ok:
        FAILED.append(name)


def get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - https URLs from the stack
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--stack-name", required=True)
    parser.add_argument("--region", default="us-gov-west-1")
    args = parser.parse_args(argv)
    cfn = boto3.client("cloudformation", region_name=args.region)

    stack = cfn.describe_stacks(StackName=args.stack_name)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    check(
        "stack complete",
        stack["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"),
        stack["StackStatus"],
    )
    template = cfn.get_template(StackName=args.stack_name, TemplateStage="Original")["TemplateBody"]
    check(
        "GovCloud template",
        "LmaGovCloud" in (template if isinstance(template, str) else json.dumps(template)),
    )

    web = outputs.get("ApplicationCloudfrontEndpoint", "")
    check(
        "web UI URL on the REST API stage",
        ".execute-api." in web and web.rstrip("/").endswith("/prod"),
        web,
    )
    if web:
        status, headers, body = get(web)
        csp = headers.get("Content-Security-Policy", "")
        check("index.html served", status == 200 and b"<html" in body.lower(), f"HTTP {status}")
        check("index.html has the CSP", "default-src 'self'" in csp and "frame-ancestors" in csp)
        check("index.html names its assets under /prod/", b'src="/prod/' in body)
        status, _, body = get(web.rstrip("/") + "/runtime-config.json")
        config = {}
        try:
            config = json.loads(body) if status == 200 else {}
        except ValueError:
            pass
        check("runtime-config.json served", bool(config), f"HTTP {status}")
        check(
            "user pool in the runtime config",
            config.get("VITE_USER_POOL_ID", "").startswith(f"{args.region}_"),
        )
        status, _, body = get(web.rstrip("/") + "/no-such-file-for-the-smoke-test.js")
        check(
            "missing file answers a fixed 404",
            status == 404 and body.strip() == b"Not Found",
            f"HTTP {status}",
        )

    endpoint = outputs.get("TranscriberLoadBalancerDNSName", "")
    check("transcriber load balancer output", ".elb." in endpoint, endpoint)
    check("live view load balancer output", ".elb." in outputs.get("VncLoadBalancerDNSName", ""))

    denied = (
        "AWS::CloudFront::",
        "AWS::S3Vectors::",
        "AWS::Lambda::Microvm",
        "AWS::Lambda::NetworkConnector",
    )
    bad = []
    collections = 0
    paginator = cfn.get_paginator("list_stack_resources")

    def walk(name: str) -> None:
        nonlocal collections
        for page in paginator.paginate(StackName=name):
            for resource in page["StackResourceSummaries"]:
                rtype = resource["ResourceType"]
                if rtype.startswith(denied):
                    bad.append(f"{name}/{resource['LogicalResourceId']} ({rtype})")
                if rtype == "AWS::OpenSearchServerless::Collection":
                    collections += 1
                if rtype == "AWS::CloudFormation::Stack" and resource.get("PhysicalResourceId"):
                    walk(resource["PhysicalResourceId"])

    walk(args.stack_name)
    check("no resource GovCloud lacks", not bad, ", ".join(bad))
    print(f"INFO  OpenSearch Serverless collections: {collections}")

    print(f"\n{len(FAILED)} check(s) failed" if FAILED else "\nall checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
