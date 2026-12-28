#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The AWS GovCloud (US) deploy test's phases, for the manual GitLab jobs.

Each phase is its own GitLab job, because a GovCloud runner's credentials last
one hour and cannot be refreshed, and a publish plus a deploy take longer than
that (see the jobs in .gitlab-ci.yml and docs/govcloud-deployment.md):

``check-role``  the credentials are the role GOVCLOUD_CI_ROLE_ARN names
``publish``     lma publish --govcloud --image-builder remote (the images are
                built by AWS CodeBuild in the GovCloud account: the runner has no
                Docker); writes the GovCloud template URL to the state file
``deploy``      lma deploy of that template, as a new stack named in the state
                file before anything is created, with --wait
``test``        the stack's structural checks (scripts/ci/govcloud_smoke.py)
``teardown``    deletes the stack the state file names, and only a stack of this
                test's own name shape

The state file (``govcloud-state.json``) passes between the jobs as an artifact.
Needs boto3 and the lma CLI (make setup-cli); no third-party package otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REGION = "us-gov-west-1"
#: The stack names this test creates, and the only ones teardown deletes. LMA
#: stack names must stay within 17 characters (a Lambda function name in the AI
#: stack is built from it).
STACK_NAME = re.compile(r"^lma-gov-[0-9]{1,9}$")
STATE_FILE = Path(os.environ.get("GOVCLOUD_STATE_FILE", "govcloud-state.json"))


def _state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def _save(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


def _require(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"{name} is not set; see docs/govcloud-deployment.md#testing-in-gitlab")
    return value


def _run(cmd: list[str]) -> None:
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def check_role() -> None:
    import boto3

    role_arn = _require("GOVCLOUD_CI_ROLE_ARN")
    match = re.fullmatch(r"arn:aws-us-gov:iam::([0-9]{12}):role/(?:.*/)?([^/]+)", role_arn)
    if not match:
        sys.exit("GOVCLOUD_CI_ROLE_ARN must be an arn:aws-us-gov:iam:: role ARN")
    account, role = match.groups()
    caller = boto3.client("sts", region_name=REGION).get_caller_identity()["Arn"]
    if not caller.startswith(f"arn:aws-us-gov:sts::{account}:assumed-role/{role}/"):
        sys.exit("the runner's credentials are not the role GOVCLOUD_CI_ROLE_ARN names")
    print(f"credentials: {caller}")


def publish() -> None:
    check_role()
    pipeline = _require("CI_PIPELINE_IID")
    bucket = os.environ.get("GOVCLOUD_ARTIFACT_BUCKET_BASENAME", "lma-govcloud-ci-artifacts")
    prefix = f"govcloud-ci/{pipeline}"
    _run(
        [
            "lma",
            "publish",
            "--source-dir",
            ".",
            "--region",
            REGION,
            "--govcloud",
            "--bucket-basename",
            bucket,
            "--prefix",
            prefix,
            "--image-builder",
            "remote",
            "--force",
        ]
    )
    url = f"https://s3.{REGION}.amazonaws.com/{bucket}-{REGION}/{prefix}/lma-main-govcloud.yaml"
    _save({**_state(), "template_url": url})


def deploy() -> None:
    check_role()
    state = _state()
    if not state.get("template_url"):
        sys.exit("no template_url in the state file: the publish job did not finish")
    stack = f"lma-gov-{_require('CI_PIPELINE_IID')}"
    if not STACK_NAME.match(stack):
        sys.exit(f"{stack} is not a name this test may create")
    # Written before anything is created, so teardown can remove a half-made stack.
    _save({**state, "stack_name": stack})
    parameters = {
        "AdminEmail": _require("GOVCLOUD_ADMIN_EMAIL"),
        "TranscriberDomainName": _require("GOVCLOUD_TRANSCRIBER_DOMAIN"),
        "TranscriberCertificateArn": _require("GOVCLOUD_TRANSCRIBER_CERTIFICATE_ARN"),
        "VncDomainName": _require("GOVCLOUD_VNC_DOMAIN"),
        "VncCertificateArn": _require("GOVCLOUD_VNC_CERTIFICATE_ARN"),
    }
    cmd = [
        "lma",
        "deploy",
        "--stack-name",
        stack,
        "--region",
        REGION,
        "--template-url",
        state["template_url"],
        "--wait",
        "--timeout",
        "50",
    ]
    for key, value in parameters.items():
        cmd += ["-p", f"{key}={value}"]
    _run(cmd)


def test() -> None:
    check_role()
    stack = _state().get("stack_name")
    if not stack:
        sys.exit("no stack_name in the state file: the deploy job did not start")
    _run(
        [sys.executable, "scripts/ci/govcloud_smoke.py", "--stack-name", stack, "--region", REGION]
    )


def teardown() -> None:
    check_role()
    stack = _state().get("stack_name")
    if not stack:
        print("no stack_name in the state file: nothing was created")
        return
    if not STACK_NAME.match(stack):
        sys.exit(f"refusing to delete {stack}: not a stack this test creates")
    _run(["lma", "delete", "--stack-name", stack, "--region", REGION, "--yes"])


PHASES = {
    "check-role": check_role,
    "publish": publish,
    "deploy": deploy,
    "test": test,
    "teardown": teardown,
}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("phase", choices=sorted(PHASES))
    PHASES[parser.parse_args(argv).phase]()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
