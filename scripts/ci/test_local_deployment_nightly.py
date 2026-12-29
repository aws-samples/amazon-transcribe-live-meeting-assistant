# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Tests of the local deployment's nightly run (scripts/ci/local_deployment_nightly.py)
and of its GitLab job, without Docker or AWS."""

from __future__ import annotations

import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import local_deployment_nightly as nightly  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
yaml = pytest.importorskip("yaml")


def _run(tmp_path: Path) -> nightly.Run:
    return nightly.Run(env={"PATH": "/usr/bin:/bin"}, logs=tmp_path / "logs")


def test_the_sign_in_password_is_kept_out_of_the_logs() -> None:
    text = "LMA is running.\n  Username:  admin\n  Password:  s3cret-Value\n  MCP: ..."
    assert "s3cret" not in nightly.redact(text)
    assert "Password:  <redacted>" in nightly.redact(text)


def test_a_smoke_scripts_reason_is_the_failure_message() -> None:
    output = 'building...\n{\n  "result": "FAILED",\n  "reason": "no summary"\n}\n'
    assert nightly.smoke_reason(output) == "no summary"
    vp = 'log\n{"ok": false, "error": "pre-join: no name input"}\n'
    assert nightly.smoke_reason(vp) == "pre-join: no name input"
    assert nightly.smoke_reason('{"result": "PASSED", "checks": []}') is None
    assert nightly.smoke_reason("no json here") is None


def test_a_failure_message_leads_with_the_error_line_not_a_separator() -> None:
    output = (
        "#27 CANCELED\n--------------------\n   1 | >>> # syntax=docker/dockerfile:1\n"
        "--------------------\ntarget lma: failed to solve: frontend grpc server closed\n"
        "--------------------\n"
    )
    reason = nightly.failure_reason(output)
    assert reason.splitlines()[0] == "target lma: failed to solve: frontend grpc server closed"
    assert "-----" not in reason
    assert nightly.failure_reason("one\ntwo") == "one\ntwo"


def test_ports_beyond_loopback_are_named() -> None:
    listed = (
        "lma-local-lma-1 127.0.0.1:8787->8787/tcp\n"
        "lma-local-transcriber-1 0.0.0.0:8081->8080/tcp, 127.0.0.1:9000->9000/tcp\n"
        "lma-local-asr-1 \n"
    )
    assert nightly.published_beyond_loopback(listed) == [
        "lma-local-transcriber-1 0.0.0.0:8081->8080/tcp"
    ]
    assert nightly.published_beyond_loopback("lma-local-lma-1 127.0.0.1:8787->8787/tcp") == []


def test_fresh_credentials_replace_the_old_ones_and_any_profile() -> None:
    env = {"AWS_PROFILE": "dev", "AWS_SESSION_TOKEN": "old", "AWS_ACCESS_KEY_ID": "old"}
    nightly.export_credentials(
        env, lambda: {"AWS_ACCESS_KEY_ID": "AKIDNEW", "AWS_SECRET_ACCESS_KEY": "secret"}
    )
    assert env == {"AWS_ACCESS_KEY_ID": "AKIDNEW", "AWS_SECRET_ACCESS_KEY": "secret"}


def test_a_step_after_a_failed_one_it_needs_is_not_run(tmp_path: Path) -> None:
    run = _run(tmp_path)
    run.results.append(nightly.Result(nightly.UP_STEP, "failed", message="AWS check"))
    step = nightly.Step("smoke", ["false"], needs=(nightly.UP_STEP,))
    result = nightly.run_step(run, step, resolve=dict)
    assert result.status == "skipped"
    assert nightly.UP_STEP in result.message


def test_a_failing_command_is_retried_and_reports_its_last_lines(tmp_path: Path) -> None:
    run = _run(tmp_path)
    step = nightly.Step("fails", ["sh", "-c", "echo attempt; echo boom >&2; exit 3"], retries=1)
    result = nightly.run_step(run, step, resolve=dict)
    assert result.status == "failed"
    assert "boom" in result.message
    log = (tmp_path / "logs" / "fails.log").read_text()
    assert log.count("attempt\n") == 2


def test_a_step_with_fresh_credentials_restarts_the_server_before_its_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(tmp_path)
    calls: list[list[str]] = []

    def fake(run_, name, command, timeout):
        calls.append(command)
        return 0, "ok"

    monkeypatch.setattr(nightly, "run_command", fake)
    resolved = []
    step = nightly.Step("smoke", ["./lma-local", "smoke"], fresh_credentials=True)
    result = nightly.run_step(
        run, step, resolve=lambda: resolved.append(1) or {"AWS_ACCESS_KEY_ID": "A"}
    )
    assert result.status == "passed"
    assert calls == [["./lma-local", "up"], ["./lma-local", "smoke"]]
    assert resolved == [1] and run.env["AWS_ACCESS_KEY_ID"] == "A"


def test_a_credentials_failure_fails_the_step(tmp_path: Path) -> None:
    def no_credentials() -> dict[str, str]:
        raise nightly.StepFailed("no AWS credentials resolve in this environment")

    step = nightly.Step("up", ["./lma-local", "up"], fresh_credentials=True)
    result = nightly.run_step(_run(tmp_path), step, resolve=no_credentials)
    assert result.status == "failed" and "no AWS credentials" in result.message


def test_the_report_has_one_case_per_step_with_failures_and_skips() -> None:
    report = nightly.junit(
        [
            nightly.Result("unit tests", "passed", 12.0, output="ok"),
            nightly.Result("up", "failed", 30.0, message="the AWS check failed\nmore"),
            nightly.Result("smoke", "skipped", message="not run: up did not pass"),
        ]
    )
    suite = ET.fromstring(report).find("testsuite")
    assert suite.get("tests") == "3"
    assert suite.get("failures") == "1" and suite.get("skipped") == "1"
    cases = suite.findall("testcase")
    assert [c.get("name") for c in cases] == ["unit tests", "up", "smoke"]
    assert cases[1].find("failure").get("message") == "the AWS check failed"
    assert cases[2].find("skipped") is not None


def test_the_report_reads_as_the_slack_summary_expects(tmp_path: Path) -> None:
    """The GitLab job feeds the report to integ-tests/junit_summary.py."""
    sys.path.insert(0, str(REPO_ROOT / "integ-tests"))
    import junit_summary  # noqa: PLC0415

    path = tmp_path / "report.xml"
    path.write_bytes(
        nightly.junit(
            [
                nightly.Result("up", "passed", 600.0),
                nightly.Result("smoke", "failed", 90.0, message="no summary"),
                nightly.Result("vp", "skipped", message="not run"),
            ]
        )
    )
    payload = junit_summary.build_payload(
        junit_summary.parse_report(path),
        status="failed",
        job_url="https://example.com/job",
        commit="0123456789",
        branch="staging_local_dep",
        title="LMA local deployment nightly",
        ran="unit tests, up, smoke, Virtual Participant, consent",
    )
    assert payload["status"].startswith("❌ LMA local deployment nightly failed")
    assert "smoke" in payload["summary"] and "no summary" in payload["summary"]
    assert (
        "Ran: unit tests, up, smoke, Virtual Participant, consent · Not run: 1"
        in payload["summary"]
    )
    assert "publish, deploy" not in payload["summary"]


def test_the_compose_plugin_is_refused_when_its_checksum_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"not the release"

    monkeypatch.setattr(nightly.urllib.request, "urlopen", lambda url, timeout: Response())
    with pytest.raises(nightly.StepFailed, match="SHA-256"):
        nightly.install_compose("x86_64", tmp_path)
    assert not (tmp_path / "docker-compose").exists()


def test_main_writes_the_report_and_resets_even_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def fake(run_, name, command, timeout):
        commands.append(command)
        return (1, "the AWS check failed") if command == ["./lma-local", "up"] else (0, "ok")

    monkeypatch.setattr(nightly, "run_command", fake)
    monkeypatch.setattr(nightly, "compose_available", lambda env: True)
    monkeypatch.setattr(nightly.time, "sleep", lambda seconds: None)
    report = tmp_path / "r.xml"
    code = nightly.main(["--report", str(report)], resolve=lambda: {"AWS_ACCESS_KEY_ID": "A"})
    assert code == 1
    assert commands[-2:] == [["./lma-local", "logs"], ["./lma-local", "reset"]]
    assert report.exists()
    statuses = {c.get("name"): c for c in ET.parse(report).getroot().iter("testcase")}
    assert statuses[nightly.UP_STEP].find("failure") is not None
    assert all(
        statuses[name].find("skipped") is not None
        for name in statuses
        if name.startswith(("smoke", "Virtual", "meeting", "only"))
    )


# ---------------------------------------------------------------- the GitLab job


def _job() -> dict:
    return yaml.safe_load((REPO_ROOT / ".gitlab-ci.yml").read_text())["local_deployment_nightly"]


def _minutes(value: str) -> int:
    assert value.endswith("m"), value
    return int(value[:-1])


def test_the_gitlab_job_runs_only_when_asked_for() -> None:
    rules = _job()["rules"]
    assert rules[-1] == {"when": "never"}
    for rule in rules[:-1]:
        assert '$LOCAL_DEP_NIGHTLY == "true"' in rule["if"]


def test_the_gitlab_job_hands_the_run_to_codebuild_and_stops_before_its_timeout() -> None:
    job = _job()
    script = "\n".join(job["script"])
    assert "scripts/ci/gitlab_remote_run.sh deploy" in script
    assert "scripts/ci/local_deployment_nightly.py" in script
    timeout = _minutes(job["timeout"])
    assert timeout < 60, "the vended credentials last one hour"
    assert _minutes(job["variables"]["RUNNER_SCRIPT_TIMEOUT"]) < timeout
    assert int(job["variables"]["LMA_LOCAL_NIGHTLY_BUILD_MINUTES"]) < _minutes(
        job["variables"]["RUNNER_SCRIPT_TIMEOUT"]
    )
    assert "--budget-minutes" in script
    assert int(job["variables"]["LMA_LOCAL_NIGHTLY_STEP_MINUTES"]) <= (
        int(job["variables"]["LMA_LOCAL_NIGHTLY_BUILD_MINUTES"]) - 5
    ), "the build's setup, the logs and the reset need time after the steps"


def test_the_gitlab_job_posts_to_slack_only_from_its_schedule() -> None:
    after = "\n".join(_job()["after_script"])
    assert "integ-tests/junit_summary.py" in after
    assert '--title "LMA local deployment nightly"' in after
    assert '"$CI_PIPELINE_SOURCE" != "schedule"' in after
    assert "SLACK_WEBHOOK_URL" in after


def test_the_nightly_script_is_valid_python_when_run_as_a_script() -> None:
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts/ci/local_deployment_nightly.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0 and "--report" in completed.stdout


def test_a_command_that_outlasts_its_timeout_is_stopped(tmp_path: Path) -> None:
    # The shell stays the parent of sleep, as ./lma-local stays docker compose's.
    started = time.monotonic()
    code, out = nightly.run_command(
        _run(tmp_path), "slow", ["sh", "-c", "echo start; sleep 20; echo done"], 1
    )
    assert code == 124
    assert "start" in out and "timed out after 1 s" in out and "done" not in out
    assert time.monotonic() - started < 10


def test_a_commands_output_is_streamed_redacted(tmp_path: Path) -> None:
    script = "print('  Password:  ' + 'hunter' + '22'); print('done')"
    code, out = nightly.run_command(_run(tmp_path), "up", [sys.executable, "-c", script], 30)
    assert code == 0 and "done" in out
    assert "hunter22" not in out and "hunter22" not in (tmp_path / "logs" / "up.log").read_text()


def test_colour_codes_in_a_steps_output_leave_the_report_readable(tmp_path: Path) -> None:
    sys.path.insert(0, str(REPO_ROOT / "integ-tests"))
    import junit_summary  # noqa: PLC0415

    path = tmp_path / "report.xml"
    output = "\x1b[0;32m\u2705 Local mode tests passed!\x1b[0m\x07"
    path.write_bytes(
        nightly.junit([nightly.Result("unit tests", "failed", 1.0, message=output, output=output)])
    )
    report = junit_summary.parse_report(path)
    assert not report.problem and report.total == 1
    assert "Local mode tests passed!" in ET.parse(path).getroot().find(".//failure").text


def test_a_missing_report_is_named_as_the_runs_not_a_shards(tmp_path: Path) -> None:
    sys.path.insert(0, str(REPO_ROOT / "integ-tests"))
    import junit_summary  # noqa: PLC0415

    payload = junit_summary.build_payload(
        junit_summary.parse_report(tmp_path / "absent.xml"),
        status="failed",
        job_url="",
        commit="abc",
        title="LMA local deployment nightly",
        ran="build, smoke",
    )
    assert "no report from the run" in payload["summary"]
    assert "shard" not in payload["summary"]


def test_steps_past_the_time_budget_are_not_started_and_a_running_one_is_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeouts: list[float] = []

    def fake(run_, name, command, timeout):
        timeouts.append(timeout)
        return 0, "ok"

    monkeypatch.setattr(nightly, "run_command", fake)
    run = _run(tmp_path)
    now = {"t": 1000.0}
    run.deadline = 1000.0 + 300
    step = nightly.Step("up", ["./lma-local", "up"], timeout=1500)
    assert nightly.run_step(run, step, resolve=dict, clock=lambda: now["t"]).status == "passed"
    assert timeouts == [300.0]
    now["t"] = 1000.0 + 250
    late = nightly.run_step(run, step, resolve=dict, clock=lambda: now["t"])
    assert late.status == "skipped" and "time budget" in late.message


def test_a_retry_with_no_budget_left_is_not_started_and_the_first_error_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []

    def fake(run_, name, command, timeout):
        calls.append(timeout)
        now["t"] += 200
        return 1, "ERROR: 429 Too Many Requests"

    monkeypatch.setattr(nightly, "run_command", fake)
    monkeypatch.setattr(nightly.time, "sleep", lambda seconds: None)
    now = {"t": 0.0}
    run = _run(tmp_path)
    run.deadline = 300.0
    step = nightly.Step("up", ["./lma-local", "up"], timeout=1500, retries=1, retry_pause=60)
    result = nightly.run_step(run, step, resolve=dict, clock=lambda: now["t"])
    assert calls == [300.0]
    assert result.status == "failed" and "429" in result.message


def test_the_credential_refresh_up_is_held_to_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], float]] = []

    def fake(run_, name, command, timeout):
        calls.append((command, timeout))
        now["t"] += timeout
        return 0, "ok"

    monkeypatch.setattr(nightly, "run_command", fake)
    now = {"t": 0.0}
    run = _run(tmp_path)
    run.deadline = 120.0
    step = nightly.Step("smoke", ["./lma-local", "smoke"], fresh_credentials=True)
    result = nightly.run_step(
        run, step, resolve=lambda: {"AWS_ACCESS_KEY_ID": "A"}, clock=lambda: now["t"]
    )
    assert calls == [(["./lma-local", "up"], 120.0)]
    assert result.status == "failed" and "time budget" in result.message
