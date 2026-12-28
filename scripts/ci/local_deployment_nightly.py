#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The local deployment's nightly run, with Amazon Bedrock on.

The GitHub workflow **Local deployment** runs the local deployment
(docs/local-deployment.md) with ``LMA_LOCAL_AWS=off``, because GitHub's runners
have no AWS credentials. This runs the same steps with credentials, so the AI
features are tested too: the GitLab job ``local_deployment_nightly`` hands it to
the remote runner's deploy project in CodeBuild (``scripts/ci/gitlab_remote_run.sh
deploy``), whose build has a Docker daemon and its service role's credentials,
and it can be run by hand on any machine with Docker and AWS credentials.

The steps, in order, each a test case of the JUnit report:

1. the local deployment's unit tests (``make test-local-mode``);
2. its compose files (``make local-compose-check``);
3. ``./lma-local up``: the images are built, the AWS check asks Amazon Bedrock
   for the two default models, and everything starts;
4. only ``127.0.0.1`` ports are published;
5. ``./lma-local smoke``: the transcript path, the MCP server and, with Amazon
   Bedrock, the meeting assistant, the summary, the wake phrase, live guidance,
   whiteboards, the agenda and speaker naming;
6. ``./lma-local vp-smoke``: a Virtual Participant to Teams' join page (one retry,
   since the page is outside this repository);
7. ``./lma-local vp-consent-check``: a meeting's consent record through the
   Virtual Participant's clients.

A step that fails leaves the later ones that need it as skipped ("not run"), and
the logs of the deployment are kept. ``./lma-local reset`` runs at the end
whatever happened.

The credentials. ``./lma-local`` passes ``AWS_PROFILE`` or the ``AWS_*`` key
variables to the server's container, and an instance profile or a container
credential endpoint (a CodeBuild build's) does not reach it. So the credentials
this process resolves are exported as key variables before ``up``, and again,
fresh, before the smoke test, with ``up`` re-run (seconds: nothing to build) so
the server gets them: the scripted meeting must not outlast a session.

The Docker Compose plugin. The remote runner installs Docker's static release,
which has no Compose; when ``docker compose`` is missing it is installed from
Docker's release, pinned with its SHA-256 below.

Usage::

    python3 scripts/ci/local_deployment_nightly.py \\
        --report local-deployment-report.xml --logs local-deployment-logs

Exit status: 0 when every step passed, 1 otherwise, 2 for a usage error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Docker Compose, for a machine whose Docker has none (the remote runner's).
COMPOSE_VERSION = "v2.40.3"
COMPOSE_SHA256 = {
    "x86_64": "dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372",
    "aarch64": "d26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137",
}
COMPOSE_PLUGIN_DIR = Path("/usr/local/lib/docker/cli-plugins")

#: The key variables ``./lma-local`` passes to the server's container.
CREDENTIAL_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

#: ``./lma-local up`` prints the sign-in password; the logs keep it out.
_PASSWORD_LINE = re.compile(r"^(\s*Password:\s*).*$", re.MULTILINE)

#: How much of a failed step's output the report's failure message carries.
_MESSAGE_LINES = 6


class StepFailed(Exception):
    """A step's own check failed; the message says why."""


@dataclass
class Step:
    """One test case: a command (or a check in this process) and what it needs."""

    name: str
    command: list[str] | None = None
    check: Callable[[], str] | None = None
    timeout: float = 600.0
    retries: int = 0
    #: Seconds to wait before a retry.
    retry_pause: float = 0.0
    needs: tuple[str, ...] = ()
    #: Export fresh credentials, then re-run ``./lma-local up`` so the server has them.
    fresh_credentials: bool = False


@dataclass
class Result:
    name: str
    status: str  # "passed", "failed" or "skipped"
    seconds: float = 0.0
    message: str = ""
    output: str = ""


@dataclass
class Run:
    """What the steps share: the environment the commands run in and the log dir."""

    env: dict[str, str]
    logs: Path | None
    results: list[Result] = field(default_factory=list)
    #: ``time.monotonic()`` by which the steps must be done (``--budget-minutes``),
    #: or None for no limit.
    deadline: float | None = None

    def time_left(self, clock: Callable[[], float] = time.monotonic) -> float | None:
        return None if self.deadline is None else self.deadline - clock()


#: The shortest time a step is started with; less than this is left for the logs
#: and ``./lma-local reset``.
_MIN_STEP_SECONDS = 60.0


def redact(text: str) -> str:
    """The output with the sign-in password line blanked."""
    return _PASSWORD_LINE.sub(r"\1<redacted>", text)


def last_lines(text: str, limit: int = _MESSAGE_LINES) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return "\n".join(lines[-limit:])


#: A line that says why a command failed: Docker's, BuildKit's and ./lma-local's.
_ERROR_LINE = re.compile(r"error|failed|lma-local:|traceback|timed out", re.IGNORECASE)


def failure_reason(text: str, limit: int = _MESSAGE_LINES) -> str:
    """The command's last error line first, then its last lines.

    The last line alone is often a separator (BuildKit frames its errors in
    dashes), so the line naming the error leads the message.
    """
    lines = [line.strip() for line in text.strip().splitlines()]
    lines = [line for line in lines if line and set(line) - set("-=#~ ")]
    errors = [line for line in lines if _ERROR_LINE.search(line)]
    tail = lines[-limit:]
    if errors and errors[-1] not in tail[:1]:
        tail = [errors[-1]] + [line for line in tail if line != errors[-1]][-(limit - 1) :]
    return "\n".join(tail)


def smoke_reason(output: str) -> str | None:
    """The reason a smoke script printed, as ``{"result": "FAILED", "reason": ...}``.

    deployment_smoke.py and vp_smoke.py end with one JSON object; the last one in
    the output is theirs.
    """
    decoder = json.JSONDecoder()
    found = None
    for match in re.finditer(r"^\{", output, flags=re.MULTILINE):
        try:
            value, _ = decoder.raw_decode(output[match.start() :])
        except ValueError:
            continue
        if isinstance(value, dict):
            found = value
    if not found:
        return None
    if found.get("result") == "FAILED" or found.get("ok") is False:
        return str(found.get("reason") or found.get("error") or found)[:400]
    return None


# ---------------------------------------------------------------- credentials


def resolve_credentials() -> dict[str, str]:
    """This process's AWS credentials as key variables, freshly resolved.

    A credential endpoint (a CodeBuild build's or an ECS task's) is asked
    directly, so a refresh never reads back the key variables an earlier call
    exported. Otherwise boto3's chain is used (a profile, an instance profile).
    """
    import boto3  # noqa: PLC0415 - only the run needs it, not the tests
    from botocore.credentials import ContainerProvider  # noqa: PLC0415

    if os.environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI") or os.environ.get(
        "AWS_CONTAINER_CREDENTIALS_FULL_URI"
    ):
        credentials = ContainerProvider().load()
    else:
        credentials = boto3.Session().get_credentials()
    if credentials is None:
        raise StepFailed("no AWS credentials resolve in this environment")
    frozen = credentials.get_frozen_credentials()
    values = {
        "AWS_ACCESS_KEY_ID": frozen.access_key,
        "AWS_SECRET_ACCESS_KEY": frozen.secret_key,
    }
    if frozen.token:
        values["AWS_SESSION_TOKEN"] = frozen.token
    return values


def export_credentials(env: dict[str, str], resolve: Callable[[], dict[str, str]]) -> None:
    """Put fresh key variables in ``env``, and no profile that would win over them."""
    values = resolve()
    for name in CREDENTIAL_VARIABLES:
        env.pop(name, None)
    env.pop("AWS_PROFILE", None)
    env.update(values)


# ---------------------------------------------------------------- compose


def compose_available(env: dict[str, str]) -> bool:
    try:
        return (
            subprocess.run(
                ["docker", "compose", "version"],
                env=env,
                capture_output=True,
                timeout=60,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def install_compose(machine: str | None = None, plugin_dir: Path = COMPOSE_PLUGIN_DIR) -> str:
    """Install the pinned Compose plugin, checked against its SHA-256."""
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(
        (machine or platform.machine()).lower()
    )
    if arch is None:
        raise StepFailed(f"no pinned Docker Compose for {machine or platform.machine()}")
    url = (
        f"https://github.com/docker/compose/releases/download/{COMPOSE_VERSION}/"
        f"docker-compose-linux-{arch}"
    )
    with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - a fixed https URL
        body = response.read()
    digest = hashlib.sha256(body).hexdigest()
    if digest != COMPOSE_SHA256[arch]:
        raise StepFailed(
            f"Docker Compose {COMPOSE_VERSION} {arch}: SHA-256 {digest} is not the pinned one"
        )
    plugin_dir.mkdir(parents=True, exist_ok=True)
    target = plugin_dir / "docker-compose"
    target.write_bytes(body)
    target.chmod(0o755)
    return f"installed Docker Compose {COMPOSE_VERSION} ({arch})"


# ---------------------------------------------------------------- the steps


def use_builder_container(env: dict[str, str]) -> str:
    """A docker-container BuildKit builder for the image builds, named in ``env``."""
    created = subprocess.run(
        [
            "docker", "buildx", "create", "--name", BUILDER_NAME,
            "--driver", "docker-container",
            "--driver-opt", f"image={BUILDKIT_IMAGE}",
            "--bootstrap",
        ],
        env=env, capture_output=True, text=True, timeout=600, check=False,
    )  # fmt: skip
    if created.returncode != 0 and "existing instance" not in (created.stderr or ""):
        raise StepFailed(failure_reason(created.stdout + created.stderr))
    env["BUILDX_BUILDER"] = BUILDER_NAME
    return f"building with the {BUILDER_NAME} builder ({BUILDKIT_IMAGE.split('@')[0]})"


def loopback_only(env: dict[str, str]) -> str:
    """Every published container port is on 127.0.0.1."""
    listed = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}} {{.Ports}}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout
    wider = published_beyond_loopback(listed)
    if wider:
        raise StepFailed("published beyond 127.0.0.1: " + "; ".join(wider))
    return listed


def published_beyond_loopback(docker_ps: str) -> list[str]:
    """The published ports in ``docker ps`` output that are not on 127.0.0.1."""
    wider = []
    for line in docker_ps.splitlines():
        for mapping in line.split(" ", 1)[-1].split(","):
            mapping = mapping.strip()
            if "->" in mapping and not mapping.startswith("127.0.0.1:"):
                wider.append(f"{line.split(' ', 1)[0]} {mapping}")
    return wider


COMPOSE_STEP = "Docker Compose"
BUILDER_STEP = "BuildKit builder"

#: The BuildKit the images are built with when ``--buildkit-container`` is given:
#: the release lma_sdk's remote image builder pins (remote_image_builder.py).
#: The remote runner's Docker Engine (27.5.1) cannot run the Dockerfile frontend
#: the local deployment's images name (``# syntax=docker/dockerfile:1``) in its
#: own BuildKit, so the build runs in a builder container, as the publish does.
BUILDKIT_IMAGE = (
    "moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c"
)
BUILDER_NAME = "lma-local-nightly"
UP_STEP = "build, AWS check and start (./lma-local up)"


def steps(env: dict[str, str], platform_name: str = "TEAMS") -> list[Step]:
    """The run's steps; ``env`` is the environment the commands run in."""
    lma = "./lma-local"
    return [
        Step("unit tests (make test-local-mode)", ["make", "test-local-mode"], timeout=900),
        Step(
            "compose files (make local-compose-check)",
            ["make", "local-compose-check"],
            timeout=300,
            needs=(COMPOSE_STEP,),
        ),
        Step(
            UP_STEP,
            [lma, "up"],
            timeout=1500,
            # Once more after a pause: the base images come from public registries,
            # which answer 429 now and then; a broken build fails both times.
            retries=1,
            retry_pause=60,
            fresh_credentials=True,
            needs=("compose files (make local-compose-check)", BUILDER_STEP),
        ),
        Step(
            "only 127.0.0.1 ports are published",
            check=lambda: loopback_only(env),
            needs=(UP_STEP,),
        ),
        Step(
            "smoke: transcript, MCP and AI features (./lma-local smoke)",
            [lma, "smoke"],
            timeout=1500,
            fresh_credentials=True,
            needs=(UP_STEP,),
        ),
        Step(
            f"Virtual Participant to the {platform_name} join page (./lma-local vp-smoke)",
            [lma, "vp-smoke", "--platform", platform_name],
            timeout=480,
            retries=1,
            needs=(UP_STEP,),
        ),
        Step(
            "meeting consent record (./lma-local vp-consent-check)",
            [lma, "vp-consent-check"],
            timeout=480,
            needs=(UP_STEP,),
        ),
    ]


def _log(run: Run, name: str, text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    sys.stdout.flush()
    if run.logs:
        run.logs.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]
        with (run.logs / f"{slug}.log").open("a", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")


def run_command(run: Run, name: str, command: list[str], timeout: float) -> tuple[int, str]:
    """Run ``command`` in the repository; its output, redacted, is streamed and returned.

    Streamed line by line, so a CI log shows a long build as it happens. A command
    that outlasts ``timeout`` is killed with its whole process group (``./lma-local``
    runs ``docker compose``, ``make`` runs pytest; either would keep the output
    open) and answers 124.
    """
    _log(run, name, f"$ {' '.join(command)}")
    process = subprocess.Popen(  # noqa: S603 - the steps' own fixed commands
        command,
        cwd=REPO_ROOT,
        env=run.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )

    def kill_group() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    timer = threading.Timer(timeout, kill_group)
    timer.start()
    lines: list[str] = []
    try:
        assert process.stdout is not None
        for line in process.stdout:
            line = redact(line.rstrip("\n"))
            lines.append(line)
            _log(run, name, line)
        code = process.wait()
    finally:
        timed_out = not timer.is_alive()
        timer.cancel()
    out = "\n".join(lines)
    if timed_out and code != 0:
        note = f"(timed out after {timeout:.0f} s)"
        _log(run, name, note)
        return 124, f"{out}\n{note}"
    return code, out


def _within_budget(run: Run, timeout: float, clock: Callable[[], float]) -> float:
    """``timeout``, cut to the time left in the run's budget."""
    left = run.time_left(clock)
    return timeout if left is None else max(1.0, min(timeout, left))


def run_step(
    run: Run,
    step: Step,
    resolve: Callable[[], dict[str, str]],
    clock: Callable[[], float] = time.monotonic,
) -> Result:
    failed_needs = [r.name for r in run.results if r.name in step.needs and r.status != "passed"]
    if failed_needs:
        return Result(step.name, "skipped", message=f"not run: {failed_needs[0]} did not pass")
    left = run.time_left(clock)
    if left is not None and left < _MIN_STEP_SECONDS:
        return Result(step.name, "skipped", message="not run: the run's time budget was used up")
    started = clock()
    _log(run, step.name, f"\n===== {step.name}")
    try:
        if step.fresh_credentials:
            export_credentials(run.env, resolve)
            if step.command and step.command[-1] != "up":
                # The server is started again with the fresh credentials; nothing
                # is rebuilt, and the data is kept.
                code, out = run_command(
                    run, step.name, ["./lma-local", "up"], _within_budget(run, 600, clock)
                )
                if code != 0:
                    raise StepFailed(
                        "./lma-local up with fresh credentials: " + failure_reason(out)
                    )
                left = run.time_left(clock)
                if left is not None and left < _MIN_STEP_SECONDS:
                    raise StepFailed("the run's time budget was used up before the step started")
        if step.check is not None:
            output = step.check()
            _log(run, step.name, output)
            return Result(step.name, "passed", clock() - started, output=output)
        assert step.command
        attempts = step.retries + 1
        code, out = 1, ""
        for attempt in range(1, attempts + 1):
            code, out = run_command(
                run, step.name, step.command, _within_budget(run, step.timeout, clock)
            )
            if code == 0:
                break
            if attempt < attempts:
                left = run.time_left(clock)
                if left is not None and left < step.retry_pause + _MIN_STEP_SECONDS:
                    # Not enough budget for a real retry: this attempt's failure,
                    # not a retry cut short, is what the report says.
                    _log(run, step.name, "(no time left in the run's budget for a retry)")
                    break
                _log(run, step.name, f"(attempt {attempt} of {attempts} failed; trying again)")
                time.sleep(step.retry_pause)
        if code != 0:
            reason = smoke_reason(out) or failure_reason(out) or f"exit status {code}"
            raise StepFailed(reason)
        return Result(step.name, "passed", clock() - started, output=out)
    except StepFailed as failed:
        return Result(step.name, "failed", clock() - started, message=str(failed))
    except Exception as error:  # noqa: BLE001 - any error is this step's failure
        return Result(
            step.name, "failed", clock() - started, message=f"{type(error).__name__}: {error}"
        )


#: Terminal colour codes, and the other characters XML 1.0 does not allow.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_NOT_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def xml_text(text: str) -> str:
    """``text`` without colour codes or characters a JUnit report cannot hold."""
    return _NOT_XML.sub("", _ANSI.sub("", text))


def junit(results: list[Result], suite: str = "local-deployment-nightly") -> bytes:
    """The results as a JUnit report, one test case per step."""
    root = ET.Element("testsuites")
    element = ET.SubElement(
        root,
        "testsuite",
        name=suite,
        tests=str(len(results)),
        failures=str(sum(r.status == "failed" for r in results)),
        errors="0",
        skipped=str(sum(r.status == "skipped" for r in results)),
        time=f"{sum(r.seconds for r in results):.1f}",
    )
    for result in results:
        case = ET.SubElement(
            element,
            "testcase",
            classname="local_deployment",
            name=result.name,
            time=f"{result.seconds:.1f}",
        )
        if result.status == "failed":
            failure = ET.SubElement(
                case,
                "failure",
                message=xml_text(result.message.splitlines()[0][:300])
                if result.message
                else "failed",
            )
            failure.text = xml_text(result.message)
        elif result.status == "skipped":
            ET.SubElement(case, "skipped", message=xml_text(result.message))
        if result.output:
            ET.SubElement(case, "system-out").text = xml_text(last_lines(result.output, 40))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def main(argv: list[str] | None = None, resolve: Callable[[], dict[str, str]] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--report", type=Path, default=Path("local-deployment-report.xml"))
    parser.add_argument("--logs", type=Path, default=None, help="a directory for each step's log")
    parser.add_argument(
        "--platform",
        default="TEAMS",
        choices=("TEAMS", "ZOOM", "GOOGLE_MEET"),
        help="the meeting platform of the Virtual Participant step",
    )
    parser.add_argument(
        "--buildkit-container",
        action="store_true",
        help=f"build the images in a docker-container BuildKit builder ({BUILDER_NAME})",
    )
    parser.add_argument(
        "--budget-minutes",
        type=float,
        default=None,
        help=(
            "stop starting steps after this long, and cut a running step's timeout to it, "
            "so a build's own time limit never ends the run before its report says why"
        ),
    )
    parser.add_argument(
        "--keep", action="store_true", help="leave the deployment running (no ./lma-local reset)"
    )
    args = parser.parse_args(argv)
    resolve = resolve or resolve_credentials

    env = dict(os.environ)
    env["LMA_LOCAL_AWS"] = "on"
    run = Run(env=env, logs=args.logs)
    if args.budget_minutes:
        run.deadline = time.monotonic() + args.budget_minutes * 60

    # Only a machine without Compose gets a step for it (the remote runner).
    if not compose_available(env):
        started = time.monotonic()
        try:
            installed = install_compose()
            run.results.append(
                Result(COMPOSE_STEP, "passed", time.monotonic() - started, output=installed)
            )
        except Exception as error:  # noqa: BLE001 - reported as this step's failure
            run.results.append(
                Result(COMPOSE_STEP, "failed", time.monotonic() - started, message=str(error))
            )

    if args.buildkit_container:
        started = time.monotonic()
        try:
            output = use_builder_container(run.env)
            run.results.append(
                Result(BUILDER_STEP, "passed", time.monotonic() - started, output=output)
            )
        except Exception as error:  # noqa: BLE001 - reported as this step's failure
            run.results.append(
                Result(BUILDER_STEP, "failed", time.monotonic() - started, message=str(error))
            )

    args.report.parent.mkdir(parents=True, exist_ok=True)
    for step in steps(run.env, args.platform):
        result = run_step(run, step, resolve)
        run.results.append(result)
        _log(
            run,
            step.name,
            f"----- {step.name}: {result.status} ({result.seconds:.0f} s)"
            + (f": {result.message}" if result.message else ""),
        )
        # After every step, so a run ended from outside (the build's own time
        # limit) still leaves the steps it finished in the report.
        args.report.write_bytes(junit(run.results))

    if any(r.status == "failed" for r in run.results):
        run_command(run, "deployment logs", ["./lma-local", "logs"], 300)
    if not args.keep:
        run_command(run, "reset", ["./lma-local", "reset"], 600)
        if args.buildkit_container:
            run_command(run, "reset", ["docker", "buildx", "rm", BUILDER_NAME], 120)

    args.report.write_bytes(junit(run.results))
    print("\n===== summary")
    for result in run.results:
        print(
            f"{result.status:7} {result.seconds:6.0f} s  {result.name}"
            + (f"  ({result.message.splitlines()[0]})" if result.message else "")
        )
    return 0 if all(r.status == "passed" for r in run.results) else 1


if __name__ == "__main__":
    sys.exit(main())
