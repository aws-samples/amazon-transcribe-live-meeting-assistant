# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the scheduled pipeline's own machinery. No AWS, no stack.

Everything else in this directory needs a deployed stack, so it runs only when
someone asks for it. These do not, and they run in the fast pipeline
(`make test-integ-plumbing`), because they cover the two pieces that decide
whether a scheduled run can report success without having tested anything:

  * ``cognito_test_user.resolve`` — where the opt-in audio test's credentials
    come from. If it silently returns nothing, that test skips.
  * the ``--no-skips`` hook in conftest.py — which turns such a skip into a
    failure, and is therefore the thing standing between a lapsed secret and a
    green nightly.
  * ``junit_summary`` — the chat notification's body. It runs in the job's
    ``after_script``, after a run that may have failed in any way, so what it
    has to do is produce a payload in every one of those cases rather than a
    traceback where the notification should have been.

The job's AWS credentials are not covered here: they are vended by the runner
rather than acquired by code in this repository, so the thing that can go wrong
is the role's trust policy, and the pipeline is what exercises it.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1] / "scripts" / "testing"))

import cognito_test_user  # noqa: E402
import failure_cause  # noqa: E402
import junit_summary  # noqa: E402
import live_meeting  # noqa: E402
import resume_rollback  # noqa: E402
import shard  # noqa: E402
import upstream_note  # noqa: E402

# No test in this module sends a request to AWS (scripts/testing/no_real_aws.py).
# Only this module: the rest of integ-tests/ calls a deployed stack on purpose and
# may share the session, so the guard is installed without being made strict, and
# the fake credentials (so a request reaches the guard rather than failing for
# want of credentials) are set per test.
from no_real_aws import _no_real_aws, fake_aws_credentials, install_guard  # noqa: F401

install_guard()
pytestmark = pytest.mark.usefixtures("fake_aws_credentials")


@pytest.fixture(autouse=True)
def _clear_credential_cache():
    """resolve() memoizes, which would leak one test's answer into the next."""
    cognito_test_user._resolve_cached.cache_clear()
    yield
    cognito_test_user._resolve_cached.cache_clear()


# ── where the test user comes from ──────────────────────────────────────────


def test_environment_credentials_are_used_when_both_are_set(monkeypatch):
    monkeypatch.setenv("LMA_TEST_USERNAME", "someone@example.com")
    monkeypatch.setenv("LMA_TEST_PASSWORD", "from-the-environment")
    monkeypatch.delenv("LMA_TEST_USER_SECRET_ID", raising=False)
    assert cognito_test_user.resolve() == ("someone@example.com", "from-the-environment")


def test_no_credentials_configured_resolves_to_none(monkeypatch):
    """The local default: nothing set, so the opt-in test skips rather than errors."""
    for name in ("LMA_TEST_USERNAME", "LMA_TEST_PASSWORD", "LMA_TEST_USER_SECRET_ID"):
        monkeypatch.delenv(name, raising=False)
    assert cognito_test_user.resolve() is None
    assert cognito_test_user.available() is False


def test_a_username_without_a_password_is_not_treated_as_configured(monkeypatch):
    """Half-set environment variables must not look like a usable credential."""
    monkeypatch.setenv("LMA_TEST_USERNAME", "someone@example.com")
    monkeypatch.delenv("LMA_TEST_PASSWORD", raising=False)
    monkeypatch.delenv("LMA_TEST_USER_SECRET_ID", raising=False)
    assert cognito_test_user.resolve() is None


def _stub_secret(monkeypatch, payload: object) -> mock.Mock:
    """Point the secret path at a fake Secrets Manager returning ``payload``.

    Returns the stub client, so a test can assert on how it was called.
    """
    monkeypatch.delenv("LMA_TEST_USERNAME", raising=False)
    monkeypatch.delenv("LMA_TEST_PASSWORD", raising=False)
    monkeypatch.setenv("LMA_TEST_USER_SECRET_ID", "lma/integ/test-user")
    client = mock.Mock()
    body = payload if isinstance(payload, str) else json.dumps(payload)
    client.get_secret_value.return_value = {"SecretString": body}
    session = mock.Mock()
    session.client.return_value = client
    monkeypatch.setattr("boto3.Session", mock.Mock(return_value=session))
    return client


def test_secret_manager_credentials_are_used_when_no_environment_variables(monkeypatch):
    client = _stub_secret(
        monkeypatch, {"username": "ci@example.com", "password": "from-the-secret"}
    )
    assert cognito_test_user.resolve("us-west-2") == ("ci@example.com", "from-the-secret")
    client.get_secret_value.assert_called_once_with(SecretId="lma/integ/test-user")


def test_email_is_accepted_as_the_username_key(monkeypatch):
    """A Cognito pool configured for email sign-in calls the username 'email'."""
    _stub_secret(monkeypatch, {"email": "ci@example.com", "password": "pw"})
    assert cognito_test_user.resolve() == ("ci@example.com", "pw")


def test_environment_variables_take_precedence_over_the_secret(monkeypatch):
    _stub_secret(monkeypatch, {"username": "secret@example.com", "password": "secret-pw"})
    monkeypatch.setenv("LMA_TEST_USERNAME", "env@example.com")
    monkeypatch.setenv("LMA_TEST_PASSWORD", "env-pw")
    assert cognito_test_user.resolve() == ("env@example.com", "env-pw")


def test_secret_missing_the_password_key_raises_rather_than_skipping(monkeypatch):
    """A malformed secret must fail loudly; returning None would skip the test."""
    _stub_secret(monkeypatch, {"username": "ci@example.com"})
    with pytest.raises(cognito_test_user.CredentialsUnavailable, match="has no password"):
        cognito_test_user.resolve()


def test_secret_that_is_not_json_raises_rather_than_skipping(monkeypatch):
    _stub_secret(monkeypatch, "not-json-at-all")
    with pytest.raises(cognito_test_user.CredentialsUnavailable, match="is not JSON"):
        cognito_test_user.resolve()


def test_unreadable_secret_raises_rather_than_skipping(monkeypatch):
    """A misspelled secret id, or a role without permission to read it."""
    monkeypatch.delenv("LMA_TEST_USERNAME", raising=False)
    monkeypatch.delenv("LMA_TEST_PASSWORD", raising=False)
    monkeypatch.setenv("LMA_TEST_USER_SECRET_ID", "lma/integ/does-not-exist")
    client = mock.Mock()
    client.get_secret_value.side_effect = RuntimeError("ResourceNotFoundException")
    session = mock.Mock()
    session.client.return_value = client
    monkeypatch.setattr("boto3.Session", mock.Mock(return_value=session))
    with pytest.raises(cognito_test_user.CredentialsUnavailable, match="could not read"):
        cognito_test_user.resolve()


def test_available_reports_false_for_a_broken_source_without_raising(monkeypatch):
    """`available()` is the skip guard, so it must not raise out of a test body."""
    _stub_secret(monkeypatch, {"username": "ci@example.com"})
    assert cognito_test_user.available() is False


# ── the notification payload built from the JUnit report ────────────────────

_PASSING_REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="0" failures="0" skipped="0" tests="3" time="412.5">
    <testcase classname="t" name="test_stack_status_is_complete" time="1.0"/>
    <testcase classname="t" name="test_appsync_reachable" time="2.0"/>
    <testcase classname="t" name="test_ws_stream_transcribes_to_meeting" time="409.5"/>
  </testsuite>
</testsuites>
"""

_FAILING_REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="1" skipped="0" tests="4" time="300.0">
    <testcase classname="t" name="test_stack_status_is_complete" time="1.0"/>
    <testcase classname="t" name="test_appsync_reachable" time="2.0"/>
    <testcase classname="t" name="test_ws_stream_transcribes_to_meeting" time="200.0">
      <failure message="AssertionError: no transcript segments were produced within 90s">
      Traceback (most recent call last):
        File "integ-tests/test_lma_integration.py", line 400, in test_ws_stream
      AssertionError: no transcript segments were produced within 90s
      </failure>
    </testcase>
    <testcase classname="t" name="test_vp_registry_lifecycle" time="97.0">
      <error message="botocore.exceptions.ClientError: AccessDenied"/>
    </testcase>
  </testsuite>
</testsuites>
"""


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "integ-tests-report.xml"
    path.write_text(body, encoding="utf-8")
    return path


def test_counts_and_duration_are_read_from_the_report(tmp_path: Path):
    report = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    assert report.problem is None
    assert (report.total, report.passed, report.failures, report.skipped) == (3, 3, 0, 0)
    assert report.duration == pytest.approx(412.5)


def test_failing_tests_are_named_with_their_assertion_in_the_summary(tmp_path: Path):
    report = junit_summary.parse_report(_write(tmp_path, _FAILING_REPORT))
    summary = junit_summary.build_summary(report, ok=False)
    assert "• test_ws_stream_transcribes_to_meeting — no transcript segments were produced within 90s" in summary
    # An <error> is a different element from a <failure> and must not be
    # dropped; the exception class is cut, the reason kept.
    assert "• test_vp_registry_lifecycle — AccessDenied" in summary
    # No traceback reaches the channel.
    assert "Traceback" not in summary and "line 400" not in summary


def test_passing_runs_do_not_list_per_test_detail(tmp_path: Path):
    report = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    summary = junit_summary.build_summary(report, ok=True)
    assert summary == "Ran: publish, deploy, tests · Skipped: 0 opt-in (0 unexpected)"


def test_a_missing_report_is_summarised_rather_than_raising(tmp_path: Path):
    """The job can die in before_script, before pytest writes anything."""
    report = junit_summary.parse_report(tmp_path / "absent.xml")
    assert report.problem is not None
    payload = junit_summary.build_payload(report, status="failed", job_url="", commit="abc")
    assert "no test results" in payload["status"]
    assert "no test report" in payload["summary"]


def test_an_unparseable_report_is_summarised_rather_than_raising(tmp_path: Path):
    """A job killed by its timeout can leave a half-written report."""
    report = junit_summary.parse_report(_write(tmp_path, "<testsuites><testsuite tests="))
    assert report.problem is not None and "Could not parse" in report.problem
    payload = junit_summary.build_payload(report, status="failed", job_url="", commit="abc")
    assert "no test results" in payload["status"]


def test_a_run_that_collected_no_tests_says_so(tmp_path: Path):
    """Zero tests with a green job would otherwise read as a passing nightly."""
    empty = '<testsuites><testsuite name="pytest" tests="0" failures="0" errors="0" '
    empty += 'skipped="0" time="0.1"/></testsuites>'
    report = junit_summary.parse_report(_write(tmp_path, empty))
    payload = junit_summary.build_payload(report, status="success", job_url="", commit="abc")
    assert not payload["status"].startswith("✅")
    assert "no tests collected" in payload["status"]
    assert "collected no tests" in payload["summary"]


def test_allowed_skips_are_counted_not_listed(tmp_path: Path):
    """A skip left in the report is one --no-skips allows: a count, not a line each."""
    body = """<testsuites>
      <testsuite name="pytest" errors="0" failures="0" skipped="1" tests="2" time="1.0">
        <testcase classname="t" name="test_ok"/>
        <testcase classname="t" name="test_ws_stream_transcribes_to_meeting">
          <skipped message="opt-in: set LMA_TEST_X=1"/>
        </testcase>
      </testsuite>
    </testsuites>"""
    report = junit_summary.parse_report(_write(tmp_path, body))
    summary = junit_summary.build_summary(report, ok=True)
    assert "Skipped: 1 opt-in (0 unexpected)" in summary
    assert "LMA_TEST_X" not in summary


def test_summary_is_capped_so_slack_accepts_the_message(tmp_path: Path):
    """Forty long failures still make a post of six short lines."""
    cases = "".join(
        f'<testcase classname="t" name="test_{i}"><failure message="{"x " * 250}"/></testcase>'
        for i in range(40)
    )
    body = (
        '<testsuites><testsuite name="pytest" errors="0" failures="40" skipped="0" '
        f'tests="40" time="10.0">{cases}</testsuite></testsuites>'
    )
    report = junit_summary.parse_report(_write(tmp_path, body))
    payload = junit_summary.build_payload(report, status="failed", job_url="", commit="abc")
    lines = [payload["status"], *payload["summary"].splitlines()]
    assert len(lines) <= 6
    assert all(len(line) <= 200 for line in lines), lines
    assert "• +38 more — see the test report" in payload["summary"]


def test_payload_keys_match_the_workflow_builder_contract(tmp_path: Path):
    """A Workflow Builder trigger silently ignores keys it does not declare."""
    report = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    payload = junit_summary.build_payload(
        report,
        status="success",
        job_url="https://example.com/jobs/1",
        commit="0123456789abcdef",
    )
    assert set(payload) == {"status", "commit", "job_url", "summary"}
    # Flat strings only: a Text variable takes nothing else.
    assert all(isinstance(value, str) for value in payload.values())
    assert payload["status"].startswith("✅ LMA nightly passed — 01234567")
    assert payload["commit"] == "01234567"
    # Bare URL, not <url|label>: Workflow Builder shows that syntax literally.
    assert payload["job_url"] == "https://example.com/jobs/1"
    # Nor backticks or asterisks, which it shows literally too.
    assert not any(mark in payload["status"] + payload["summary"] for mark in ("`", "*", "<http"))


@pytest.mark.parametrize(
    ("job_status", "expected"),
    [
        ("success", "✅ LMA nightly passed"),
        ("failed", "❌ LMA nightly failed"),
        ("canceled", "⚠️ LMA nightly canceled"),
    ],
)
def test_job_status_decides_the_headline(tmp_path: Path, job_status: str, expected: str):
    report = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    payload = junit_summary.build_payload(report, status=job_status, job_url="", commit="abc")
    assert payload["status"].startswith(expected)


def test_a_green_job_with_failures_in_its_report_is_flagged(tmp_path: Path):
    """The two disagreeing is itself worth saying, rather than posting green."""
    report = junit_summary.parse_report(_write(tmp_path, _FAILING_REPORT))
    payload = junit_summary.build_payload(report, status="success", job_url="", commit="abc")
    assert payload["status"].startswith("⚠️ LMA nightly passed, but its report does not")
    assert "2 failed / 2 passed" in payload["status"]


def test_the_cli_prints_a_json_payload(tmp_path: Path, capsys):
    path = _write(tmp_path, _PASSING_REPORT)
    exit_code = junit_summary.main(
        [
            "--report",
            str(path),
            "--status",
            "success",
            "--job-url",
            "https://example.com/jobs/1",
            "--pipeline-url",
            "https://example.com/pipelines/7",
            "--commit",
            "0123456789abcdef",
            "--branch",
            "develop",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    # stdout is the payload and nothing else: the job pipes it into a file curl
    # posts verbatim, so a stray print there would corrupt the request body.
    payload = json.loads(captured.out)
    assert payload["status"] == "✅ LMA nightly passed — develop 01234567 · 3 passed · 7 min"
    # A pass links the pipeline, not the report job's own short log.
    assert payload["job_url"] == "https://example.com/pipelines/7"
    # The readable form goes to stderr, which is what the job log shows.
    assert payload["status"] in captured.err
    assert "https://example.com/pipelines/7" in captured.err


def test_the_cli_succeeds_when_there_is_no_report(tmp_path: Path, capsys):
    """after_script must still get a payload out of a job that died early."""
    exit_code = junit_summary.main(["--report", str(tmp_path / "absent.xml"), "--status", "failed"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"].startswith("❌ LMA nightly failed at tests")
    assert "no test report" in payload["summary"]


def test_a_failed_publish_stage_names_the_stage_rather_than_the_missing_report(
    tmp_path: Path, capsys
):
    """The publish job has no report to write, and that is not the news."""
    exit_code = junit_summary.main(
        [
            "--report",
            str(tmp_path / "absent.xml"),
            "--status",
            "failed",
            "--stage",
            "publish",
            "--commit",
            "0123456789abcdef",
            "--branch",
            "develop",
            "--job-url",
            "https://example.com/jobs/1",
            "--pipeline-url",
            "https://example.com/pipelines/7",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "❌ LMA nightly failed at publish — develop 01234567 · no tests ran"
    # Says the stack is untouched, which is the thing worth knowing at 8pm.
    assert payload["summary"] == "Ran: publish (failed) · Not run: deploy, tests (the stack is unchanged)"
    # The failed job's log is where the reason is.
    assert payload["job_url"] == "https://example.com/jobs/1"


def test_a_failed_deploy_stage_says_what_state_it_left_the_stack_in(tmp_path: Path, capsys):
    """A stack whose rollback could not finish needs resuming, so its state is named."""
    cause = tmp_path / "failure-cause.txt"
    cause.write_text(
        "Stack is UPDATE_ROLLBACK_FAILED: its rollback could not finish.\n"
        "Failed:\n• AISTACK/CodeBuildRun: build did not complete\n    npm ERR! code E404\n"
    )
    exit_code = junit_summary.main(
        [
            "--report",
            str(tmp_path / "absent.xml"),
            "--status",
            "failed",
            "--stage",
            "deploy",
            "--cause",
            str(cause),
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"].startswith("❌ LMA nightly failed at deploy")
    lines = payload["summary"].splitlines()
    assert lines == [
        "Cause: AISTACK/CodeBuildRun: build did not complete — npm ERR! code E404",
        "Ran: publish, deploy (failed; stack left UPDATE_ROLLBACK_FAILED) · Not run: tests",
    ]


def test_the_tests_stage_is_the_default_and_still_summarises_the_report(tmp_path: Path, capsys):
    """Passing no --stage must not change what the tests job posts."""
    report = _write(tmp_path, _PASSING_REPORT)
    exit_code = junit_summary.main(["--report", str(report), "--status", "success"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"].startswith("✅ LMA nightly passed")
    assert "3 passed" in payload["status"]
    assert "Not run" not in payload["summary"]


def test_an_unknown_stage_is_refused_rather_than_silently_mislabelled(tmp_path: Path):
    """A typo in the job definition must fail loudly, not post a wrong label."""
    with pytest.raises(SystemExit):
        junit_summary.main(
            ["--report", str(tmp_path / "absent.xml"), "--status", "failed", "--stage", "deployy"]
        )


def test_a_failed_stage_quotes_the_last_specific_line_of_its_log_cause(tmp_path: Path, capsys):
    """One line of why, from what failure_cause.log_cause writes; the artifact has the rest."""
    log = "\n".join(
        ["Installing..."]
        + [f"npm ERR! step {i}" for i in range(20)]
        + ["ERROR: npm run build exited 2", "make: *** [build] Error 2"]
    )
    cause = tmp_path / "failure-cause.txt"
    cause.write_text(failure_cause.describe("publish", log, None))
    assert cause.read_text().startswith("… ")  # more decisive lines than it keeps
    junit_summary.main(
        [
            "--report",
            str(tmp_path / "absent.xml"),
            "--status",
            "failed",
            "--stage",
            "publish",
            "--cause",
            str(cause),
        ]
    )
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary.splitlines()[0] == "Cause: ERROR: npm run build exited 2"


def test_a_rollback_that_needs_a_person_is_the_cause_quoted(tmp_path: Path, capsys):
    log = "Error: the resumed rollback did not complete.\nERROR: something else\n"
    cause = tmp_path / "failure-cause.txt"
    cause.write_text(failure_cause.describe("deploy", log, ["Stack is UPDATE_ROLLBACK_FAILED: stuck."]))
    junit_summary.main(
        ["--report", str(tmp_path / "absent.xml"), "--status", "failed", "--stage", "deploy"]
        + ["--cause", str(cause)]
    )
    lines = json.loads(capsys.readouterr().out)["summary"].splitlines()
    assert lines[0].startswith("Cause: Tonight's deploy already tried to resume that rollback")
    assert "stack left UPDATE_ROLLBACK_FAILED" in lines[1]


def test_an_empty_or_missing_cause_leaves_the_failed_stage_post_unchanged(
    tmp_path: Path, capsys
):
    """The after_script always creates the file, and empty means nothing to quote."""
    empty = tmp_path / "failure-cause.txt"
    empty.write_text("")
    args = ["--report", str(tmp_path / "absent.xml"), "--status", "failed", "--stage", "publish"]
    junit_summary.main(args)
    plain = json.loads(capsys.readouterr().out)["summary"]
    junit_summary.main(args + ["--cause", str(empty)])
    assert json.loads(capsys.readouterr().out)["summary"] == plain
    junit_summary.main(args + ["--cause", str(tmp_path / "absent.txt")])
    assert json.loads(capsys.readouterr().out)["summary"] == plain


def test_a_long_cause_keeps_the_post_inside_its_budget(tmp_path: Path, capsys):
    cause = tmp_path / "failure-cause.txt"
    cause.write_text("\n".join(f"• line {i} " + "word " * 80 for i in range(100)))
    junit_summary.main(
        [
            "--report",
            str(tmp_path / "absent.xml"),
            "--status",
            "failed",
            "--stage",
            "deploy",
            "--cause",
            str(cause),
        ]
    )
    summary = json.loads(capsys.readouterr().out)["summary"]
    (cause_line,) = [line for line in summary.splitlines() if line.startswith("Cause:")]
    assert cause_line.startswith("Cause: line 0 word")
    assert len(cause_line) <= 160
    assert len(summary.splitlines()) == 2


# ── why a publish or deploy failed ──────────────────────────────────────────


def test_the_decisive_lines_of_a_job_log_are_quoted():
    log = "\n".join(
        ["Installing...", "\x1b[31mERROR: npm run build exited 2\x1b[0m", "Done", "make: *** [build] Error 2"]
    )
    assert failure_cause.log_cause(log) == [
        "ERROR: npm run build exited 2",
        "make: *** [build] Error 2",
    ]


def test_a_log_with_no_decisive_line_is_quoted_from_its_end():
    log = "\n".join(f"step {i}" for i in range(40))
    lines = failure_cause.log_cause(log)
    assert lines[-1] == "step 39"
    assert len(lines) == failure_cause.MAX_LOG_LINES


def test_a_job_that_wrote_no_output_is_said_to_have_failed_in_setup():
    text = failure_cause.describe("publish", None, None)
    assert "before its main step started" in text


_T0 = datetime(2026, 10, 30, 0, 17, tzinfo=timezone.utc)
_ROOT = "arn:aws:cloudformation:us-west-2:1:stack/root/a"
_CHILD = "arn:aws:cloudformation:us-west-2:1:stack/root-CHILD/b"


def _event(stack_id, minutes, logical, status, reason="", rtype="AWS::Lambda::Function", physical=None):
    return {
        "StackId": stack_id,
        "Timestamp": _T0 + timedelta(minutes=minutes),
        "LogicalResourceId": logical,
        "ResourceStatus": status,
        "ResourceStatusReason": reason,
        "ResourceType": rtype,
        "PhysicalResourceId": physical if physical is not None else logical,
    }


class _Paged:
    def __init__(self, pages):
        self._pages = pages

    def paginate(self, **kwargs):
        return self._pages(**kwargs)


class _StubCfn:
    """Events newest first, as describe_stack_events returns them."""

    def __init__(self, events, resources=(), status="UPDATE_ROLLBACK_COMPLETE"):
        self._events = events
        self._resources = resources
        self._status = status

    def describe_stacks(self, StackName):
        return {"Stacks": [{"StackStatus": self._status}]}

    def get_paginator(self, name):
        if name == "describe_stack_events":
            return _Paged(
                lambda StackName: [{"StackEvents": sorted(
                    [e for e in self._events if e["StackId"] == StackName or (StackName == "root" and e["StackId"] == _ROOT)],
                    key=lambda e: e["Timestamp"], reverse=True,
                )}]
            )
        return _Paged(lambda StackName: [{"StackResourceSummaries": list(self._resources)}])


def _failed_update_events():
    return [
        # Last night's successful update, which must not be reported.
        _event(_ROOT, -1440, "root", "UPDATE_IN_PROGRESS", "User Initiated", "AWS::CloudFormation::Stack", _ROOT),
        _event(_ROOT, -1439, "Old", "UPDATE_FAILED", "an old failure"),
        _event(_ROOT, 0, "root", "UPDATE_IN_PROGRESS", "User Initiated", "AWS::CloudFormation::Stack", _ROOT),
        _event(_CHILD, 1, "CodeBuildRun", "UPDATE_FAILED",
               "Received response status [FAILED] from custom resource. Message returned: "
               "build did not complete - status: [FAILED] (RequestId: abc)", "Custom::CodeBuildRun"),
        _event(_ROOT, 2, "CHILD", "UPDATE_FAILED",
               "Embedded stack x was not successfully updated", "AWS::CloudFormation::Stack", _CHILD),
        _event(_ROOT, 2, "Other", "UPDATE_FAILED", "Resource update cancelled"),
        _event(_ROOT, 2, "root", "UPDATE_ROLLBACK_IN_PROGRESS", "The following resource(s) failed",
               "AWS::CloudFormation::Stack", _ROOT),
        _event(_ROOT, 5, "Image", "UPDATE_FAILED", "Resource handler returned message: did not stabilize"),
    ]


class _StubCodeBuild:
    def list_builds_for_project(self, projectName):
        return {"ids": ["p:new", "p:old"]}

    def batch_get_builds(self, ids):
        return {"builds": [
            {
                "id": "p:new",
                "buildStatus": "FAILED",
                "startTime": _T0 + timedelta(seconds=30),
                "phases": [{"phaseType": "BUILD", "phaseStatus": "FAILED",
                            "contexts": [{"message": "Error while executing command: docker build"}]}],
                "logs": {"groupName": "g", "streamName": "s"},
            },
        ]}


class _StubLogs:
    def get_log_events(self, **kwargs):
        lines = [
            "[Container] 2026/10/30 Running command docker build",
            "Step 2/23 : FROM node AS builder",
            "Get https://public.ecr.aws/x: net/http: TLS handshake timeout",
            "",
            "[Container] 2026/10/30 Command did not exit successfully docker build exit status 1",
            "after the failure",
        ]
        return {"events": [{"message": line + "\n"} for line in lines]}


def test_a_deploy_cause_names_the_nested_resource_and_its_build_log():
    """The CodeBuild run's own log is where the actual reason is."""
    cfn = _StubCfn(
        _failed_update_events(),
        resources=[{"ResourceType": "AWS::CodeBuild::Project", "PhysicalResourceId": "p"}],
    )
    lines = failure_cause.stack_cause(cfn, _StubCodeBuild(), _StubLogs(), "root")
    text = "\n".join(lines)
    assert lines[0].startswith("Stack is UPDATE_ROLLBACK_COMPLETE: it rolled back")
    assert "• CHILD → CodeBuildRun: build did not complete - status: [FAILED]" in text
    assert "RequestId" not in text
    assert "CodeBuild BUILD phase: Error while executing command: docker build" in text
    assert "TLS handshake timeout" in text
    assert "after the failure" not in text


def test_a_deploy_cause_separates_rollback_failures_and_skips_cascades_and_old_runs():
    lines = failure_cause.stack_cause(
        _StubCfn(_failed_update_events(), status="UPDATE_ROLLBACK_FAILED"),
        _StubCodeBuild(), _StubLogs(), "root",
    )
    text = "\n".join(lines)
    assert "tries to resume it first" in lines[0]
    assert text.index("CodeBuildRun") < text.index("during the rollback") < text.index("Image")
    assert "Image: did not stabilize" in text
    assert "Other" not in text
    assert "old failure" not in text


def test_an_operation_older_than_the_job_is_not_reported_as_its_cause(tmp_path: Path, capsys):
    """A deploy refused before CloudFormation started must not inherit last night's failure."""
    lines = failure_cause.stack_cause(
        _StubCfn(_failed_update_events()), _StubCodeBuild(), _StubLogs(), "root",
        since=_T0 + timedelta(hours=20),
    )
    assert lines == ["Stack is UPDATE_ROLLBACK_COMPLETE: it rolled back to its previous "
                     "build and is usable, so the next night can deploy over it."]
    text = failure_cause.describe("deploy", "Error: template URL not readable", lines)
    assert "Error: template URL not readable" in text
    assert "CodeBuildRun" not in text


def test_the_job_start_time_is_parsed_from_gitlabs_format():
    parsed = failure_cause._parse_time("2026-10-30T00:12:36Z")
    assert parsed == datetime(2026, 10, 30, 0, 12, 36, tzinfo=timezone.utc)
    assert failure_cause._parse_time("") is None
    assert failure_cause._parse_time("not a time") is None


def test_a_build_log_longer_than_one_page_is_read_to_the_failure():
    pages = {
        None: {"events": [{"message": "Step 1/2\n"}], "nextForwardToken": "t1"},
        "t1": {"events": [{"message": "net/http: TLS handshake timeout\n"},
                          {"message": "[Container] Command did not exit successfully\n"}],
               "nextForwardToken": "t2"},
    }

    class Logs:
        calls = 0

        def get_log_events(self, **kwargs):
            Logs.calls += 1
            return pages[kwargs.get("nextToken")]

    lines = failure_cause._build_log_cause(Logs(), "g", "s")
    assert lines[-1] == "net/http: TLS handshake timeout"
    assert Logs.calls == 2


def test_a_child_reported_failed_twice_has_its_failures_listed_once():
    """The parent reports a child's failure in the update and again in the rollback."""
    events = _failed_update_events() + [
        _event(_ROOT, 6, "CHILD", "UPDATE_FAILED",
               "Embedded stack x was not successfully updated", "AWS::CloudFormation::Stack", _CHILD),
    ]
    failures = failure_cause.own_failures(_StubCfn(events), "root", _T0)
    assert [f["where"] for f in failures].count("CHILD → CodeBuildRun") == 1


def test_the_quoted_build_is_the_newest_failed_one_before_the_resource_failed():
    """Across every project in the stack, not the first project listed."""

    def build(build_id, minutes, message):
        return {
            "id": build_id,
            "buildStatus": "FAILED",
            "startTime": _T0 + timedelta(minutes=minutes),
            "phases": [{"phaseType": "BUILD", "phaseStatus": "FAILED", "contexts": [{"message": message}]}],
            "logs": {},
        }

    builds = {
        "ui": [build("ui:1", 0.2, "ui build, older")],
        "img": [build("img:1", 0.5, "image build, the one"), build("img:2", 3, "after the failure")],
    }

    class CodeBuild:
        def list_builds_for_project(self, projectName):
            return {"ids": [b["id"] for b in builds[projectName]]}

        def batch_get_builds(self, ids):
            # Deliberately out of order: the API promises none.
            return {"builds": [b for p in builds.values() for b in p if b["id"] in ids][::-1]}

    cfn = _StubCfn(
        [],
        resources=[
            {"ResourceType": "AWS::CodeBuild::Project", "PhysicalResourceId": "ui"},
            {"ResourceType": "AWS::CodeBuild::Project", "PhysicalResourceId": "img"},
        ],
    )
    quoted: set[str] = set()
    window = (_T0, _T0 + timedelta(minutes=1))
    lines = failure_cause._build_cause(CodeBuild(), None, cfn, "child", window, quoted)
    assert lines == ["CodeBuild BUILD phase: image build, the one"]
    # Quoted once: another resource failing in the same window does not repeat it.
    assert failure_cause._build_cause(CodeBuild(), None, cfn, "child", window, quoted) == [
        "CodeBuild BUILD phase: ui build, older"
    ]


def test_a_resume_that_failed_tonight_is_said_to_need_a_person():
    log = "Error: the resumed rollback did not complete.\n✗ CHILD → Image: did not stabilize\n"
    text = failure_cause.describe("deploy", log, ["Stack is UPDATE_ROLLBACK_FAILED: ..."])
    assert "needs a person" in text


def test_a_stack_cause_is_preferred_to_the_log_but_the_log_fills_in_when_it_says_nothing():
    stack_lines = ["Stack is UPDATE_COMPLETE."]
    text = failure_cause.describe("deploy", "Error: No updates are to be performed", stack_lines)
    assert text.splitlines() == ["Stack is UPDATE_COMPLETE.", "Error: No updates are to be performed"]
    assert failure_cause.describe("deploy", "Error: x", ["Stack is A.", "Failed:"]) == "Stack is A.\nFailed:"


def test_the_cause_script_never_fails_the_after_script(tmp_path: Path, capsys):
    """No credentials, no stack: still a cause from the log, and exit 0."""
    log = tmp_path / "deploy-output.log"
    log.write_text("Error: something broke\n")
    with mock.patch.object(failure_cause, "_stack_cause_or_none", return_value=None):
        code = failure_cause.main(["--stage", "deploy", "--log", str(log), "--stack", "s"])
    assert code == 0
    assert "Error: something broke" in capsys.readouterr().out


# ── resuming a stuck rollback ───────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_sleeping_in_the_rollback_wait():
    with mock.patch.object(resume_rollback.time, "sleep") as sleep:
        yield sleep


def test_the_wait_starts_only_once_the_stack_has_left_the_stuck_state(
    _no_sleeping_in_the_rollback_wait,
):
    """The waiter would read a lingering UPDATE_ROLLBACK_FAILED as a final failure."""
    cfn = mock.Mock()
    order = []
    cfn.describe_stacks.side_effect = lambda StackName: order.append("describe") or {
        "Stacks": [{"StackStatus": "UPDATE_ROLLBACK_FAILED" if len(order) < 3 else "UPDATE_ROLLBACK_IN_PROGRESS"}]
    }
    cfn.get_waiter.return_value.wait.side_effect = lambda **kw: order.append("wait")
    resume_rollback.resume_if_stuck(cfn, "s")
    assert order == ["describe", "describe", "describe", "wait"]
    assert _no_sleeping_in_the_rollback_wait.call_count == 1


def test_a_stack_in_any_other_state_is_left_alone():
    cfn = mock.Mock()
    cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_COMPLETE"}]}
    assert resume_rollback.resume_if_stuck(cfn, "s") is False
    cfn.continue_update_rollback.assert_not_called()


def test_a_resumed_rollback_that_fails_names_the_resources_that_failed_again(capsys):
    """The waiter's error names only the final status; the reasons are in the events."""
    cfn = mock.Mock()
    cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_FAILED"}]}
    cfn.get_waiter.return_value.wait.side_effect = RuntimeError("Waiter encountered a terminal failure state")
    failed = [{"where": "CHILD → Image", "reason": "Resource handler returned message: did not stabilize"}]
    with mock.patch.object(resume_rollback.failure_cause, "own_failures", return_value=failed):
        with pytest.raises(RuntimeError):
            resume_rollback.resume_if_stuck(cfn, "s")
    out = capsys.readouterr().out
    assert "✗ CHILD → Image: did not stabilize" in out
    # A line the cause step's log reader picks out of deploy-output.log.
    assert failure_cause.log_cause(out)[:1] == ["Error: the resumed rollback did not complete."]


def test_a_resumed_rollback_still_running_after_the_wait_is_not_called_failed(capsys):
    """Running out of waiting time is not a failure that needs a person."""
    cfn = mock.Mock()
    cfn.describe_stacks.side_effect = [
        {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_FAILED"}]},
        {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_IN_PROGRESS"}]},
        {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_IN_PROGRESS"}]},
    ]
    cfn.get_waiter.return_value.wait.side_effect = RuntimeError("Max attempts exceeded")
    with mock.patch.object(resume_rollback.failure_cause, "own_failures", return_value=[]):
        with pytest.raises(RuntimeError):
            resume_rollback.resume_if_stuck(cfn, "s")
    out = capsys.readouterr().out
    assert "still running" in out
    assert "needs a person" not in failure_cause.describe("deploy", out, ["Stack is X."])


def test_only_a_failed_status_line_is_treated_as_decisive():
    log = "Status: UPDATE_IN_PROGRESS\nStatus: UPDATE_ROLLBACK_FAILED\n"
    assert failure_cause.log_cause(log) == ["Status: UPDATE_ROLLBACK_FAILED"]


def test_a_stuck_rollback_is_resumed_without_skipping_resources_and_awaited():
    cfn = mock.Mock()
    cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_FAILED"}]}
    assert resume_rollback.resume_if_stuck(cfn, "s") is True
    cfn.continue_update_rollback.assert_called_once_with(StackName="s")
    cfn.get_waiter.assert_called_once_with("stack_rollback_complete")
    cfn.get_waiter.return_value.wait.assert_called_once()


# ── the post's shape: short on a pass, at most six lines on a failure ─────


def _shard_reports(tmp_path: Path, failing: int) -> list[Path]:
    """Three shard reports; shard 2 has ``failing`` LMA failures, the rest pass."""
    paths = []
    for shard_index in (1, 2, 3):
        cases = "".join(f'<testcase classname="t" name="test_ok_{shard_index}_{i}"/>' for i in range(5))
        cases += '<testcase classname="t" name="test_opt_in"><skipped message="opt-in"/></testcase>'
        bad = failing if shard_index == 2 else 0
        cases += "".join(
            f'<testcase classname="t" name="test_broken_{i}">'
            f'<failure message="AssertionError: thing {i} broke. Long detail follows">trace</failure>'
            "</testcase>"
            for i in range(bad)
        )
        folder = tmp_path / f"shard{shard_index}"
        folder.mkdir()
        paths.append(
            _write(
                folder,
                f'<testsuites><testsuite name="pytest" tests="{6 + bad}" failures="{bad}" '
                f'errors="0" skipped="1" time="600">{cases}</testsuite></testsuites>',
            )
        )
    return paths


def _post(tmp_path: Path, capsys, args: list[str]) -> tuple[dict, list[str]]:
    """The payload, and the post's lines as the workflow template renders them."""
    assert junit_summary.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    return payload, [payload["status"], *payload["summary"].splitlines(), payload["job_url"]]


_CI_ARGS = [
    "--commit",
    "1134038e5aaaa",
    "--branch",
    "develop",
    "--job-url",
    "https://example.com/jobs/9",
    "--pipeline-url",
    "https://example.com/pipelines/7",
]


def test_a_passing_night_is_three_lines(tmp_path: Path, capsys) -> None:
    reports = [str(p) for p in _shard_reports(tmp_path, failing=0)]
    payload, lines = _post(tmp_path, capsys, ["--report", *reports, "--status", "success", *_CI_ARGS])
    assert lines == [
        "✅ LMA nightly passed — develop 1134038e · 15 passed · 30 min",
        "Ran: publish, deploy, tests (3 shards) · Skipped: 3 opt-in (0 unexpected)",
        "https://example.com/pipelines/7",
    ]


def test_a_night_with_one_failure_names_it_and_why(tmp_path: Path, capsys) -> None:
    reports = [str(p) for p in _shard_reports(tmp_path, failing=1)]
    payload, lines = _post(tmp_path, capsys, ["--report", *reports, "--status", "failed", *_CI_ARGS])
    assert lines == [
        "❌ LMA nightly failed at tests (shard 2) — develop 1134038e · 1 failed / 15 passed",
        "• test_broken_0 — thing 0 broke",
        "Ran: publish, deploy, tests (3 shards) · Skipped: 3 opt-in (0 unexpected)",
        "https://example.com/pipelines/7/test_report",
    ]


def test_a_night_with_five_failures_lists_two_and_counts_the_rest(tmp_path: Path, capsys) -> None:
    reports = [str(p) for p in _shard_reports(tmp_path, failing=5)]
    agents = []
    for shard_index, text in ((1, ""), (2, "ROOT CAUSE: the speech engine returned no text\nEVIDENCE: x\n")):
        agent = tmp_path / f"triage-report-{shard_index}.txt"
        agent.write_text(text)
        agents.append(str(agent))
    agents.append(str(tmp_path / "triage-report-3.txt"))  # absent: the agent did not run
    payload, lines = _post(
        tmp_path,
        capsys,
        ["--report", *reports, "--status", "failed", *_CI_ARGS, "--agent-report", *agents],
    )
    assert lines[0] == "❌ LMA nightly failed at tests (shard 2) — develop 1134038e · 5 failed / 15 passed"
    assert lines[1:4] == [
        "• test_broken_0 — thing 0 broke",
        "• test_broken_1 — thing 1 broke",
        "• +3 more — see the test report",
    ]
    assert lines[4] == "Cause (triage agent, shard 2): the speech engine returned no text"
    assert lines[5].startswith("Ran: publish, deploy, tests (3 shards)")
    # Six lines of message, and the link the template puts under them.
    assert len(lines) == 7


def test_a_failure_without_triage_has_no_cause_line(tmp_path: Path, capsys) -> None:
    reports = [str(p) for p in _shard_reports(tmp_path, failing=2)]
    absent = [str(tmp_path / f"triage-report-{i}.txt") for i in (1, 2, 3)]
    _, lines = _post(
        tmp_path, capsys, ["--report", *reports, "--status", "failed", *_CI_ARGS, "--agent-report", *absent]
    )
    assert not any(line.startswith("Cause") for line in lines)
    assert len(lines) == 5  # headline, two failures, what ran, the link


def test_a_stage_failure_before_the_tests_is_three_lines_with_its_cause(tmp_path: Path, capsys) -> None:
    cause = tmp_path / "failure-cause.txt"
    cause.write_text(
        "Stack is UPDATE_ROLLBACK_COMPLETE: it rolled back.\nFailed:\n• WEBSOCKET/Service: Task failed\n"
    )
    payload, lines = _post(
        tmp_path,
        capsys,
        [
            "--report",
            str(tmp_path / "absent.xml"),
            "--status",
            "failed",
            "--stage",
            "deploy",
            "--cause",
            str(cause),
            *_CI_ARGS,
        ],
    )
    assert lines == [
        "❌ LMA nightly failed at deploy — develop 1134038e · no tests ran",
        "Cause: WEBSOCKET/Service: Task failed",
        "Ran: publish, deploy (failed; stack left UPDATE_ROLLBACK_COMPLETE) · Not run: tests",
        "https://example.com/jobs/9",
    ]


def test_a_stream_without_segments_names_the_engine_its_record_names(tmp_path: Path) -> None:
    """The engine the WS stream probe read from the meeting record (#1671) survives the cut."""
    import ws_stream_probe  # pylint: disable=import-outside-toplevel

    message = ws_stream_probe.no_segments_message(
        {"call_id": "ws-probe-20261225T024845", "transcription_engine": "TRANSCRIBE"}
    )
    body = (
        '<testsuites><testsuite name="pytest" tests="1" failures="1" errors="0" skipped="0">'
        '<testcase classname="t" name="test_ws_stream_transcribes_to_meeting">'
        f'<failure message="AssertionError: {message}">trace</failure></testcase>'
        "</testsuite></testsuites>"
    )
    summary = junit_summary.build_summary(junit_summary.parse_report(_write(tmp_path, body)), ok=False)
    (bullet,) = [line for line in summary.splitlines() if line.startswith("•")]
    assert bullet.endswith("(engine: Amazon Transcribe)"), bullet
    assert "0 transcript segments" in bullet


def test_an_unexpected_skip_is_counted_and_its_reason_quoted(tmp_path: Path) -> None:
    body = (
        '<testsuites><testsuite name="pytest" tests="2" failures="1" errors="0" skipped="1">'
        '<testcase classname="t" name="test_layer"><failure message="skipped under --no-skips, '
        "which this run forbids: ('/b/test_x.py', 99, 'Skipped: no MCP servers layer is attached')\"/>"
        "</testcase>"
        '<testcase classname="t" name="test_opt"><skipped message="opt-in"/></testcase>'
        "</testsuite></testsuites>"
    )
    summary = junit_summary.build_summary(junit_summary.parse_report(_write(tmp_path, body)), ok=False)
    assert "• test_layer — unexpected skip: no MCP servers layer is attached [run setup]" in summary
    assert "Skipped: 1 opt-in (1 unexpected)" in summary


# ── the coverage lines ────────────────────────────────────────────────────

_GROUPED_REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="0" failures="1" skipped="0" tests="5" time="100.0">
  <testcase classname="integ-tests.test_lma_integration" name="test_stack_status_is_complete" time="1.0"/>
  <testcase classname="integ-tests.test_lma_integration" name="test_output_present[A]" time="0.1"/>
  <testcase classname="integ-tests.test_lma_integration" name="test_output_present[B]" time="0.1"/>
  <testcase classname="integ-tests.test_lma_integration" name="test_appsync_reachable" time="2.0"/>
  <testcase classname="integ-tests.test_lma_integration" name="test_ws_stream_transcribes_to_meeting" time="90.0">
    <failure message="AssertionError: no transcript segments">trace</failure>
  </testcase>
</testsuite></testsuites>
"""


def test_only_what_failed_is_named(tmp_path: Path, capsys):
    """A passing test is a count; only what did not pass gets a line."""
    report = _write(tmp_path, _GROUPED_REPORT)
    junit_summary.main(["--report", str(report), "--status", "failed"])
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert "• test_ws_stream_transcribes_to_meeting — no transcript segments" in summary
    assert "stack_status_is_complete" not in summary
    assert "output_present" not in summary


def test_a_pass_gives_the_count_and_the_nights_duration(tmp_path: Path, capsys):
    """The duration is the pipeline's, from --started, when it is given."""
    cases = "".join(
        f'<testcase classname="integ-tests.test_ci_plumbing" name="test_p{i}" time="0.01"/>'
        for i in range(30)
    )
    cases += (
        '<testcase classname="integ-tests.test_asr" name="test_a"><skipped message="off"/></testcase>'
        '<testcase classname="integ-tests.test_asr" name="test_b"><skipped message="off"/></testcase>'
        '<testcase classname="integ-tests.test_asr" name="test_c" time="1.0"/>'
    )
    path = _write(
        tmp_path,
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" '
        f'errors="0" failures="0" skipped="2" tests="33" time="200.0">{cases}</testsuite></testsuites>',
    )
    report = junit_summary.parse_report(path)
    started = "2026-12-25T07:00:00Z"
    now = datetime(2026, 12, 25, 8, 39, tzinfo=timezone.utc)
    payload = junit_summary.build_payload(
        report, status="success", job_url="", commit="abcdef0123", branch="develop", started=started, now=now
    )
    assert payload["status"] == "✅ LMA nightly passed — develop abcdef01 · 31 passed · 99 min"
    assert payload["summary"] == "Ran: publish, deploy, tests · Skipped: 2 opt-in (0 unexpected)"
    # Without --started, the reports' own test time.
    junit_summary.main(["--report", str(path), "--status", "success"])
    assert json.loads(capsys.readouterr().out)["status"].endswith("· 31 passed · 3 min")


# ── the triage agent's report, as the notification sees it ──────────────────


def test_the_agent_reports_root_cause_is_the_cause_line(tmp_path: Path, capsys):
    report = _write(tmp_path, _FAILING_REPORT)
    agent = tmp_path / "triage-report.txt"
    agent.write_text(
        "ROOT CAUSE: the transcriber rejected the upgrade\n\nEVIDENCE: a log line\n\nNEXT STEP: redeploy\n"
    )
    junit_summary.main(["--report", str(report), "--status", "failed", "--agent-report", str(agent)])
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert "Cause (triage agent): the transcriber rejected the upgrade" in summary
    # The rest of the agent's report stays in the artifacts.
    assert "EVIDENCE" not in summary and "NEXT STEP" not in summary
    # The deterministic detail is still there: the agent adds to it, never
    # replaces it.
    assert "test_ws_stream_transcribes_to_meeting" in summary


def test_an_empty_or_absent_agent_report_changes_nothing(tmp_path: Path, capsys):
    """A green run touches the file; a disabled agent writes nothing to it."""
    report = _write(tmp_path, _FAILING_REPORT)
    empty = tmp_path / "triage-report.txt"
    empty.write_text("")
    undetermined = tmp_path / "triage-undetermined.txt"
    undetermined.write_text("ROOT CAUSE: not determined — no log access\n")
    quoted = tmp_path / "triage-quoted.txt"
    quoted.write_text('ROOT CAUSE: "not determined"\n')
    outputs = []
    for agent in (empty, tmp_path / "nope", undetermined, quoted):
        junit_summary.main(["--report", str(report), "--status", "failed", "--agent-report", str(agent)])
        outputs.append(json.loads(capsys.readouterr().out)["summary"])
    junit_summary.main(["--report", str(report), "--status", "failed"])
    without = json.loads(capsys.readouterr().out)["summary"]
    assert "Cause" not in without
    assert outputs == [without] * 4


def test_a_verbose_agent_cannot_crowd_out_the_test_results(tmp_path: Path, capsys):
    """The facts outrank the interpretation: the agent gets one capped line."""
    report = _write(tmp_path, _FAILING_REPORT)
    agent = tmp_path / "triage-report.txt"
    agent.write_text("ROOT CAUSE: " + "long reasoning " * 200 + "\n" + "padding line\n" * 2000)
    junit_summary.main(["--report", str(report), "--status", "failed", "--agent-report", str(agent)])
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert "test_ws_stream_transcribes_to_meeting" in summary
    (cause,) = [line for line in summary.splitlines() if line.startswith("Cause")]
    assert len(cause) <= 160
    assert "padding" not in summary


def test_the_agent_refuses_to_run_without_read_only_credentials(monkeypatch):
    """It would otherwise inherit the nightly's administrative credentials."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import failure_agent  # noqa: PLC0415

    monkeypatch.setattr(failure_agent, "AGENT_ENABLED", True)
    monkeypatch.setattr(failure_agent, "AGENT_ROLE_ARN", "")
    # Would raise if reached: nothing may be launched without the role.
    monkeypatch.setattr(
        failure_agent, "ensure_claude_code", lambda: pytest.fail("launched without a role")
    )
    assert (
        failure_agent.run_failure_agent(
            report_path=Path("x.xml"), log_path=Path("x.log"), stack="s", region="us-west-2"
        )
        is None
    )


def test_the_agent_brief_gives_the_run_window_in_epoch_milliseconds(tmp_path: Path):
    """The agent cannot compute a timestamp: command substitution is denied."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import failure_agent  # noqa: PLC0415

    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuites><testsuite name="pytest" tests="1" time="600.0" '
        'timestamp="2026-11-12T01:40:00+00:00"><testcase classname="a" name="b"/>'
        "</testsuite></testsuites>"
    )
    brief = failure_agent.build_brief(report, tmp_path / "none.log", "stack", "us-west-2")
    # 01:35 to 01:55 UTC: the run's 10 minutes and 5 either side.
    assert "--start-time 1794447300000 --end-time 1794448500000" in brief


def test_the_agent_brief_survives_a_report_without_a_timestamp(tmp_path: Path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import failure_agent  # noqa: PLC0415

    report = tmp_path / "report.xml"
    report.write_text("<testsuites><testsuite/></testsuites>")
    brief = failure_agent.build_brief(report, tmp_path / "none.log", "s", "us-west-2")
    assert "Run window: unknown" in brief


def test_the_commands_the_agent_was_denied_are_read_from_its_output():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import failure_agent  # noqa: PLC0415

    stdout = json.dumps(
        {
            "result": "ROOT CAUSE: not determined",
            "permission_denials": [
                {"tool_name": "Bash", "tool_input": {"command": "aws logs x $(date)"}},
            ],
        }
    )
    assert failure_agent._denied_commands(stdout) == ["Bash: aws logs x $(date)"]
    assert failure_agent._denied_commands("not json") == []
    assert failure_agent._denied_commands(json.dumps({"result": "ok"})) == []


def test_the_agent_is_off_unless_explicitly_enabled(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import failure_agent  # noqa: PLC0415

    monkeypatch.setattr(failure_agent, "AGENT_ENABLED", False)
    monkeypatch.setattr(
        failure_agent, "_readonly_credentials", lambda: pytest.fail("ran while disabled")
    )
    assert (
        failure_agent.run_failure_agent(
            report_path=Path("x.xml"), log_path=Path("x.log"), stack="s", region="us-west-2"
        )
        is None
    )


# ---------------------------------------------------------------------------
# The nightly pipeline's own configuration
# ---------------------------------------------------------------------------


def _nightly_deploy_command() -> str:
    """The nightly deploy job's `lma deploy` command line, comments stripped.

    Read as text rather than parsed: the file uses YAML anchors and GitLab's
    own `!reference` tags, and the assertions below are about which flags are
    on a command line, which does not need a parse.

    Comments are removed first, and deliberately so. The job carries a comment
    explaining why each flag is there, naming the flags -- so a substring
    search over the raw job passes even with the flag deleted from the command,
    which is exactly the sort of test that looks like a guard and is not.
    """
    config = (Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text()
    job = config.split("nightly_deploy:", 1)[1].split("\nnightly_integ_tests:", 1)[0]
    lines = [
        line for line in job.splitlines() if not line.lstrip().lstrip("-").strip().startswith("#")
    ]
    return "\n".join(lines)


def test_the_nightly_deploy_refuses_to_pass_off_an_unchanged_stack() -> None:
    """The nightly deploys so the suite can test what was just built.

    If CloudFormation declines the update as a no-op, the stack keeps running
    the code it already had and every result afterwards describes that older
    code while the summary says otherwise. The flag is what turns that into a
    red pipeline, and nothing else in the run can detect it -- which is why it
    is asserted here rather than left to review.
    """
    deploy_job = _nightly_deploy_command()
    assert "lma deploy" in deploy_job, "could not locate the nightly deploy command"
    assert "--fail-if-unchanged" in deploy_job, (
        "the nightly deploy must fail when CloudFormation finds no changes, or a "
        "stack that has stopped tracking develop reports green"
    )


def test_the_nightly_deploy_waits_for_the_stack_before_testing_it() -> None:
    """Without --wait the suite races the update it just started."""
    assert "--wait" in _nightly_deploy_command()


def test_the_nightly_deploy_resumes_a_stuck_rollback_before_deploying() -> None:
    """Otherwise one failed rollback fails every night after it."""
    deploy_job = _nightly_deploy_command()
    assert "integ-tests/resume_rollback.py" in deploy_job
    assert deploy_job.index("resume_rollback.py") < deploy_job.index("lma deploy")


def test_the_nightly_publish_and_deploy_capture_what_the_cause_step_reads() -> None:
    """The after_script reads $NIGHTLY_STAGE-output.log; a renamed file quotes nothing."""
    config = (Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text()
    assert '--log "$NIGHTLY_STAGE-output.log"' in config
    assert "--cause failure-cause.txt" in config
    assert '--since "$CI_JOB_STARTED_AT"' in config
    publish = config.split("nightly_publish:", 1)[1].split("\nnightly_deploy:", 1)[0]
    assert "| tee publish-output.log" in publish
    assert "| tee -a deploy-output.log" in _nightly_deploy_command()


def _minutes(value: str) -> int:
    assert value.endswith("m"), value
    return int(value[:-1])


def test_the_nightly_publish_runs_in_codebuild_with_its_docker() -> None:
    """The runners cannot run Docker, so the job hands the whole publish to CodeBuild.

    It must build every image in that build (LMA_IMAGE_BUILDER=local there), with
    --force, and the build's own limit must end before the job's script does, so
    an overrun is reported by the build rather than cut off with the job.
    """
    import yaml

    root = Path(__file__).resolve().parents[1]
    job = yaml.safe_load((root / ".gitlab-ci.yml").read_text())["nightly_publish"]
    script = "\n".join(job["script"])
    assert "scripts/ci/gitlab_remote_run.sh deploy" in script
    after = script.split("scripts/ci/gitlab_remote_run.sh deploy", 1)[1]
    assert "--env LMA_IMAGE_BUILDER=local" in after.split("-- lma publish", 1)[0]
    assert "-- lma publish" in after and "--force" in after
    variables = job["variables"]
    assert "LMA_IMAGE_BUILDER" not in variables, "the job itself builds nothing"
    build_minutes = int(variables["LMA_NIGHTLY_PUBLISH_BUILD_MINUTES"])
    assert build_minutes < _minutes(variables["RUNNER_SCRIPT_TIMEOUT"]) < _minutes(job["timeout"])
    # Nothing on the runner needs Docker, SAM, Node or the AWS CLI any more.
    setup = "\n".join(job["before_script"])
    for tool in ("aws-sam-cli", "nodejs.org", "awscli-exe"):
        assert tool not in setup, tool
    wrapper = (root / "scripts/ci/gitlab_remote_run.sh").read_text()
    assert "--create-if-missing" in wrapper and "--upstream-ref HEAD" in wrapper


def test_a_skip_from_an_off_by_default_feature_is_not_an_environment_gap() -> None:
    """`--no-skips` must distinguish a gap from a feature nobody enabled.

    The flag exists so a run that exercised nothing cannot report green. But a
    test for a feature that is off by default has nothing to exercise until
    somebody opts in, and enabling it on the nightly stack is a decision about
    that stack's deploy time and cost. Without this exemption, merging such a
    test turns every nightly run red and the only ways out are reverting the
    test or dropping `--no-skips` entirely.
    """
    import conftest

    assert conftest._is_deselected_by_marker(_marked("optional_feature")) is True
    assert conftest._is_deselected_by_marker(_marked("live")) is True
    assert conftest._is_deselected_by_marker(_marked("external_meeting")) is True
    # A skip with no marker is still a gap, which is the whole point.
    assert conftest._is_deselected_by_marker(_marked(None)) is False


def _marked(name):
    """A stand-in for a pytest item carrying (or lacking) one marker."""

    class Item:
        def get_closest_marker(self, marker):
            return object() if name is not None and marker == name else None

    return Item()


def test_the_voice_enrollment_test_is_marked_as_an_optional_feature() -> None:
    """It needs EnableVoiceEnrollment, which is off by default.

    Asserted on the source rather than by collecting the suite, which would
    need AWS credentials.
    """
    source = (
        Path(__file__).resolve().parent / "test_lma_integration.py"
    ).read_text()
    head = source.split("def test_voice_enrollment_consent_lifecycle", 1)[0]
    assert head.rstrip().endswith("@pytest.mark.optional_feature"), (
        "test_voice_enrollment_consent_lifecycle must carry the "
        "optional_feature marker, or --no-skips reports its clean skip as a "
        "failure on every deployment that has not enabled the feature"
    )


class _FakeCfn:
    """list_stack_resources + describe_stacks, for the voice-enrollment probe."""

    def __init__(self, asr_outputs):
        self._asr_outputs = asr_outputs

    def get_paginator(self, _name):
        resources = [
            {
                "ResourceType": "AWS::CloudFormation::Stack",
                "LogicalResourceId": "AISTACK",
                "PhysicalResourceId": "arn:aws:cloudformation:us-east-1:123456789012:stack/ai/1",
            }
        ]
        if self._asr_outputs is not None:
            resources.append(
                {
                    "ResourceType": "AWS::CloudFormation::Stack",
                    "LogicalResourceId": "ASRMICROVMSTACK",
                    "PhysicalResourceId": "arn:aws:cloudformation:us-east-1:123456789012:stack/asr/1",
                }
            )
        paginator = mock.Mock()
        paginator.paginate.return_value = [{"StackResourceSummaries": resources}]
        return paginator

    def describe_stacks(self, StackName):
        assert "asr" in StackName
        return {
            "Stacks": [
                {
                    "Outputs": [
                        {"OutputKey": key, "OutputValue": value}
                        for key, value in self._asr_outputs.items()
                    ]
                }
            ]
        }


@pytest.mark.parametrize(
    ("asr_outputs", "expected"),
    [
        (
            {
                "AsrModelBundleId": "parakeet-tdt-v3-live-nemotron35-sortformer",
                "AsrSpeakerModelId": "none",
            },
            "the active bundle parakeet-tdt-v3-live-nemotron35-sortformer has none",
        ),
        (None, "ASR MicroVM engine"),
        (
            {"AsrModelBundleId": "parakeet-tdt-v3-titanet-small", "AsrSpeakerModelId": "titanet-small"},
            None,
        ),
    ],
)
def test_the_voice_enrollment_probe_detects_a_stack_that_cannot_enroll(
    monkeypatch: pytest.MonkeyPatch, asr_outputs, expected
) -> None:
    """Skipped with the real reason, not failed with advice to set EnableMicrovmAsr."""
    import voice_enrollment_probe

    monkeypatch.setattr(
        voice_enrollment_probe.boto3, "client", lambda *_a, **_k: _FakeCfn(asr_outputs)
    )
    reason = voice_enrollment_probe.enrollment_unavailable_reason("lma-test", "us-east-1")
    if expected is None:
        assert reason is None
    else:
        assert expected in reason
        if asr_outputs is not None:
            assert "EnableMicrovmAsr" not in reason


def test_the_google_meet_test_is_marked_as_an_external_meeting() -> None:
    """It needs LMA_TEST_MEET_URL, and Google Meet may turn its guest away.

    Without the marker, the scheduled run's --no-skips would turn either skip
    into a failure.
    """
    source = (Path(__file__).resolve().parent / "test_meet_end_to_end.py").read_text()
    head = source.split("def test_vp_transcribes_speech_and_chat_from_a_google_meet", 1)[0]
    assert head.rstrip().endswith("@pytest.mark.external_meeting")


# ── The guest-free live meeting test (test_vp_live_meeting.py) ──────────────
#
# What is tested here is what decides whether a scheduled run can pass without
# having joined a meeting: the gate, the secret, and the verdicts. The meeting
# value used below is the documentation's placeholder, not a real meeting.

_MEET_LINK = "https://meet.google.com/abc-defg-hij"


@pytest.mark.parametrize(
    "value, expected",
    [("1", True), ("true", True), ("yes", True), ("", False), ("0", False), ("false", False), ("no", False)],
)
def test_the_live_meeting_test_is_switched_on_only_by_its_flag(value, expected) -> None:
    assert live_meeting.enabled({"LMA_TEST_VP_LIVE_MEETING": value}) is expected
    assert live_meeting.enabled({}) is False


def test_the_live_meeting_secret_has_a_default_name_and_can_be_renamed() -> None:
    assert live_meeting.secret_id({}) == "lma/integ-tests/live-meeting"
    assert live_meeting.secret_id({"LMA_TEST_LIVE_MEETING_SECRET_ID": " other/name "}) == "other/name"


@pytest.mark.parametrize(
    "raw",
    [_MEET_LINK, json.dumps({"url": _MEET_LINK}), json.dumps({"meeting_id": "abc-defg-hij"})],
)
def test_a_google_meet_secret_can_be_a_bare_link_or_json(raw) -> None:
    meeting = live_meeting.parse_secret(raw, "s")
    assert meeting.platform == "GOOGLE_MEET"
    assert live_meeting.google_meet_code(meeting.meeting_id) == "abc-defg-hij"


def test_a_secret_can_name_another_platform_with_a_password() -> None:
    meeting = live_meeting.parse_secret(
        json.dumps({"platform": "zoom", "meeting_id": "1234567890", "passcode": "pw-1234"}), "s"
    )
    assert (meeting.platform, meeting.meeting_id, meeting.password) == ("ZOOM", "1234567890", "pw-1234")


@pytest.mark.parametrize(
    "raw, message",
    [
        ("", "is empty"),
        ("{not json", "does not parse"),
        (json.dumps(["x-secret-value"]), "is not a JSON object"),
        (json.dumps({"platform": "SKYPE", "url": "x-secret-value"}), "names platform"),
        (json.dumps({"link": "x-secret-value"}), "has no meeting"),
        ("https://meet.google.com/lookup/x-secret-value", "/lookup/"),
        (json.dumps({"url": "https://example.com/x-secret-value"}), "Google Meet meeting code"),
    ],
)
def test_a_malformed_secret_fails_without_quoting_its_value(raw, message) -> None:
    """Each is a failure, not a skip, and the message names the key, not the value."""
    with pytest.raises(live_meeting.LiveMeetingUnavailable, match=message) as caught:
        live_meeting.parse_secret(raw, "lma/integ-tests/live-meeting")
    assert "x-secret-value" not in str(caught.value)
    assert "lma/integ-tests/live-meeting" in str(caught.value)


def _secrets_session(payload=None, error=None):
    client = mock.Mock()
    if error is not None:
        client.get_secret_value.side_effect = error
    else:
        client.get_secret_value.return_value = payload
    session = mock.Mock()
    session.client.return_value = client
    return mock.Mock(return_value=session), client


def test_the_meeting_is_read_from_the_default_secret() -> None:
    factory, client = _secrets_session({"SecretString": _MEET_LINK})
    meeting = live_meeting.resolve("us-west-2", env={}, session_factory=factory)
    assert meeting.platform == "GOOGLE_MEET"
    factory.assert_called_once_with(region_name="us-west-2")
    client.get_secret_value.assert_called_once_with(SecretId="lma/integ-tests/live-meeting")


def test_an_unreadable_live_meeting_secret_fails_with_what_to_do() -> None:
    """A missing secret or a role without access to it, once the test is switched on."""
    factory, _ = _secrets_session(error=RuntimeError("ResourceNotFoundException"))
    with pytest.raises(live_meeting.LiveMeetingUnavailable) as caught:
        live_meeting.resolve(
            "us-west-2", env={"LMA_TEST_LIVE_MEETING_SECRET_ID": "lma/x"}, session_factory=factory
        )
    text = str(caught.value)
    assert "'lma/x'" in text and "ResourceNotFoundException" in text
    assert "LMA_TEST_VP_LIVE_MEETING" in text and "us-west-2" in text


def test_a_binary_live_meeting_secret_fails() -> None:
    factory, _ = _secrets_session({"SecretBinary": b"x"})
    with pytest.raises(live_meeting.LiveMeetingUnavailable, match="no SecretString"):
        live_meeting.resolve(None, env={}, session_factory=factory)


def test_the_meeting_does_not_show_its_link_in_repr_or_in_redacted_text() -> None:
    meeting = live_meeting.LiveMeeting("GOOGLE_MEET", _MEET_LINK, "pw-1234")
    assert "abc" not in repr(meeting) and "pw-1234" not in repr(meeting)
    text = f"joined {_MEET_LINK}; code abc-defg-hij, also abcdefghij; pw-1234"
    assert meeting.redact(text) == "joined <meeting>; code <meeting>, also <meeting>; <meeting>"
    assert meeting.redact(None) == ""


@pytest.mark.parametrize(
    "status, expected",
    [("JOINING", None), ("MANUAL_ACTION_REQUIRED", None), ("JOINED", "joined"), ("ACTIVE", "joined"),
     ("FAILED", "left"), ("COMPLETED", "left"), ("ENDED", "left")],
)
def test_join_state(status, expected) -> None:
    assert live_meeting.join_state({"status": status}) == expected


def test_a_vp_alone_in_a_meeting_passes_only_by_completing_through_the_watchdog() -> None:
    ok = {"status": "COMPLETED", "endTrigger": "attendees-left"}
    assert live_meeting.left_on_its_own_problem(ok) is None
    # Zoom's participants-pane poll may see it first.
    polled = {"status": "COMPLETED", "endTrigger": "participants-watchdog"}
    assert live_meeting.left_on_its_own_problem(polled) is None
    # The SDK joins end an alone meeting through their own participant lists.
    for trigger in ("sdk-participants", "acs-participants"):
        assert live_meeting.left_on_its_own_problem({"status": "COMPLETED", "endTrigger": trigger}) is None
    assert "still ACTIVE" in live_meeting.left_on_its_own_problem({"status": "ACTIVE"})
    assert "expected COMPLETED" in live_meeting.left_on_its_own_problem(
        {"status": "ENDED", "endTrigger": "attendees-left"}
    )
    assert "expected COMPLETED" in live_meeting.left_on_its_own_problem({"status": "FAILED"})
    assert "'navigated-away'" in live_meeting.left_on_its_own_problem(
        {"status": "COMPLETED", "endTrigger": "navigated-away"}
    )


@pytest.mark.parametrize(
    "launch_type, expected",
    [("FARGATE", ("COMPLETED",)), ("ec2", ("COMPLETED",)), ("MICROVM", ("ENDED", "COMPLETED")),
     (None, ("ENDED", "COMPLETED"))],
)
def test_completed_is_required_after_an_end_only_where_a_shutdown_handler_runs(launch_type, expected) -> None:
    assert live_meeting.statuses_after_end(launch_type) == expected


def test_a_vp_ended_from_lma_passes_with_an_accepted_status_and_the_tests_reason() -> None:
    reason = "ended by the test"
    for status in ("ENDED", "COMPLETED"):
        assert live_meeting.ended_from_lma_problem({"status": status, "endReason": reason}, reason) is None
    ecs = live_meeting.statuses_after_end("FARGATE")
    assert "expected COMPLETED" in live_meeting.ended_from_lma_problem(
        {"status": "ENDED", "endReason": reason}, reason, ecs
    )
    assert "FAILED" in live_meeting.ended_from_lma_problem({"status": "FAILED", "endReason": reason}, reason)
    assert "ACTIVE" in live_meeting.ended_from_lma_problem({"status": "ACTIVE"}, reason)
    assert "endReason" in live_meeting.ended_from_lma_problem({"status": "ENDED", "endReason": "x"}, reason)


def test_wait_for_returns_the_last_value_when_time_runs_out() -> None:
    now = [0.0]
    values = iter([None, "", 0])
    result = live_meeting.wait_for(
        lambda: next(values), timeout=10, interval=5,
        clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    assert result == 0


def test_the_status_trail_records_each_change_once() -> None:
    trail = live_meeting.StatusTrail()
    for status in ("JOINING", "JOINING", "JOINED", "ACTIVE", "ACTIVE", "COMPLETED"):
        trail.note({"status": status})
    assert str(trail) == "JOINING -> JOINED -> ACTIVE -> COMPLETED"
    assert trail.reached(("ACTIVE",)) and not trail.reached(("FAILED",))


def test_the_live_meeting_tests_are_opt_in_external_meetings() -> None:
    """Without the marker, the scheduled run's --no-skips would fail its opt-in skip every night."""
    import test_vp_live_meeting

    names = [m.name for m in test_vp_live_meeting.pytestmark]
    assert "external_meeting" in names, names
    assert "skipif" in names, names


def test_the_consent_objection_leave_test_is_opt_in_twice_and_never_skips_once_switched_on() -> None:
    """It needs a live meeting and LMA_TEST_CONSENT=1, as it changes Meeting Consent while it runs."""
    import test_vp_consent_objection_leave as module

    names = [m.name for m in module.pytestmark]
    assert "external_meeting" in names and "optional_feature" in names, names
    assert names.count("skipif") == 2, names
    source = (Path(__file__).resolve().parent / "test_vp_consent_objection_leave.py").read_text()
    assert "pytest.skip(" not in source
    assert "importorskip" not in source


def test_the_live_meeting_tests_never_skip_once_switched_on() -> None:
    """Once opted in, every way of not joining is a failure; a skip would pass under the marker."""
    source = (Path(__file__).resolve().parent / "test_vp_live_meeting.py").read_text()
    assert "pytest.skip(" not in source
    assert "importorskip" not in source


def test_the_desktop_video_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_DESKTOP_VIDEO=1 and a stack that keeps desktop key frames.

    Without the marker, the scheduled run's --no-skips would turn their opt-in
    skip into a failure every night.
    """
    import test_desktop_video

    names = [m.name for m in test_desktop_video.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_browser_video_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_BROWSER_VIDEO=1, and change two deployment-wide settings while they run."""
    import test_browser_video

    names = [m.name for m in test_browser_video.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_stream_page_video_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_STREAM_PAGE_VIDEO=1, Chromium and a display."""
    import test_stream_page_video

    names = [m.name for m in test_stream_page_video.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_stream_page_audio_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_STREAM_PAGE_AUDIO=1, Chromium and a display, and change two settings for the run."""
    import test_stream_page_audio

    names = [m.name for m in test_stream_page_audio.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_stream_page_audio_tab_is_the_one_the_share_picks() -> None:
    """The picker flag picks a tab by title, so the stand-in tab has to carry it."""
    from stream_page_probe import MEETING_TAB_TITLE, meeting_tab_html

    html = meeting_tab_html("remote.wav")
    assert f"<title>{MEETING_TAB_TITLE}</title>" in html
    assert 'src="remote.wav"' in html and "autoplay" in html and "loop" in html


def test_the_stream_page_audio_probe_reads_the_frames_the_page_sent() -> None:
    from stream_page_probe import AudioPageRun, _read_sent_frames

    run = AudioPageRun()
    _read_sent_frames(run, [
        '{"callEvent": "CONSENT_SETTINGS"}',
        '{"callEvent": "START", "callId": "Weekly - 1", "clientType": "STREAM_AUDIO"}',
        b"\x00\x01", b"\x02\x03", "not json",
    ])
    assert run.start_frame["callId"] == "Weekly - 1"
    assert run.audio_frames == 2
    assert run.start_video_sent is False
    _read_sent_frames(run, ['{"callEvent": "START_VIDEO", "callId": "Weekly - 1"}'])
    assert run.start_video_sent is True


def test_the_stream_page_probe_finds_the_meeting_in_the_page_link() -> None:
    from stream_page_probe import _call_id_from

    assert _call_id_from("#/calls/Weekly%20sync%20-%202026-11-24") == "Weekly sync - 2026-11-24"
    assert _call_id_from("") is None


def test_the_browser_video_probe_expects_a_key_frame_for_each_slide_it_showed() -> None:
    """A slide counts once its first two seconds of video went out, placed after the session's offset."""
    from browser_video_probe import Leg, expected_timestamps
    from desktop_video_probe import LEAD_SECONDS, Media

    media = Media(Path("."), (), [8, 8, 8], [0.0, 8.0, 16.0], b"", Path("x.mp4"))
    leg = Leg(call_id="c", client_type="STREAM_AUDIO", fragments_sent=5)
    # Ten seconds sent: the first two slides were shown, the third was not.
    assert expected_timestamps(media, leg) == [LEAD_SECONDS, LEAD_SECONDS + 8.0]
    assert expected_timestamps(media, leg, 100.0) == [100.0 + LEAD_SECONDS, 108.0 + LEAD_SECONDS]


def test_the_browser_extension_probe_records_the_meeting_at_the_start_frame() -> None:
    """The id is kept from the first START frame, so a later failure can still clean up."""
    import browser_extension_probe as probe

    result = probe.Result()
    probe.record_start(result, bytes([0, 1]))
    probe.record_start(result, "not json")
    probe.record_start(result, json.dumps({"callEvent": "SPEAKER_CHANGE", "callId": "x"}))
    assert result.call_id == ""
    probe.record_start(result, json.dumps({"callEvent": "START", "callId": "m-1"}))
    probe.record_start(result, json.dumps({"callEvent": "START", "callId": "m-2"}))
    assert result.call_id == "m-1"
    assert result.start_frame["callId"] == "m-1"
    # A START without an id leaves nothing to clean up, not a meeting named "None".
    nameless = probe.Result()
    probe.record_start(nameless, json.dumps({"callEvent": "START", "callId": None}))
    assert nameless.call_id == ""


def test_the_browser_extension_probe_reports_a_failed_user_teardown() -> None:
    import browser_extension_probe as probe

    stack = probe.Stack(name="s", region="us-east-1", outputs={}, table="t")
    failed = mock.Mock(returncode=1, stderr="user not found", stdout="")
    with mock.patch.object(probe.subprocess, "run", return_value=failed):
        with pytest.raises(RuntimeError, match="exited 1: user not found"):
            probe.delete_test_user(stack, "t@example.com")
    with mock.patch.object(probe.subprocess, "run", return_value=mock.Mock(returncode=0)):
        probe.delete_test_user(stack, "t@example.com")


def test_every_marker_used_in_the_suite_is_registered() -> None:
    """An unregistered marker is silently ignored, so the exemption would lapse."""
    registered = (Path(__file__).resolve().parent / "pytest.ini").read_text()
    for marker in ("live", "optional_feature", "external_meeting"):
        assert f"    {marker}:" in registered, f"{marker} is not registered in pytest.ini"


def test_the_meeting_consent_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_CONSENT=1, and change a deployment-wide setting while they run.

    Without the marker, the scheduled run's --no-skips would turn their opt-in
    skip into a failure every night.
    """
    import test_consent_evidence_verdicts
    import test_meeting_consent

    for module in (test_meeting_consent, test_consent_evidence_verdicts):
        names = [m.name for m in module.pytestmark]
        assert "optional_feature" in names, (module.__name__, names)
        assert "skipif" in names, (module.__name__, names)


def test_the_guidance_checks_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_GUIDANCE_CHECKS=1, and change a deployment-wide setting."""
    import test_guidance_checks

    names = [m.name for m in test_guidance_checks.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_transcript_deletion_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_TRANSCRIPT_DELETION=1, and change a deployment-wide setting."""
    import test_transcript_deletion

    names = [m.name for m in test_transcript_deletion.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_recording_deletion_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_RECORDING_DELETION=1, and change a deployment-wide setting."""
    import test_recording_deletion

    names = [m.name for m in test_recording_deletion.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_assistant_profile_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_ASSISTANT_PROFILE=1, and change a deployment-wide setting."""
    import test_assistant_profile

    names = [m.name for m in test_assistant_profile.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_assistant_skills_tests_are_opt_in_optional_features() -> None:
    """They need LMA_TEST_ASSISTANT_SKILLS=1, change a deployment-wide setting and write a skill."""
    import test_assistant_skills

    names = [m.name for m in test_assistant_skills.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_skills_log_line_reader_reads_the_assistants_line() -> None:
    """The line strands_meeting_assist_function logs for each request offered skills."""
    import assistant_profile_probe

    match = assistant_profile_probe.SKILLS_LINE.search(
        "Skills: offered=launch-review, notes not offered=integ-tests-zephyr-checklist"
    )
    assert match["offered"] == "launch-review, notes"
    assert match["not_offered"] == "integ-tests-zephyr-checklist"
    assert assistant_profile_probe.OFFERED_LINE.search("MCP servers: offered=a not offered=none")


def test_the_meeting_export_test_runs_by_default() -> None:
    """It writes and cleans up meetings of its own, so it needs no opt-in variable."""
    import test_meeting_export

    assert not getattr(test_meeting_export, "pytestmark", None)
    assert test_meeting_export.SUMMARY_TIMEOUT_S >= 10 * 60


def test_the_large_meeting_export_case_is_opt_in() -> None:
    """The case that writes more than 6 MB of transcript needs LMA_TEST_LARGE_EXPORT=1."""
    import test_meeting_export

    case = test_meeting_export.test_a_large_export_is_answered_with_a_link_for_ten_minutes
    (mark,) = [m for m in case.pytestmark if m.name == "skipif"]
    assert mark.args == (os.environ.get("LMA_TEST_LARGE_EXPORT") != "1",)
    assert "LMA_TEST_LARGE_EXPORT=1" in mark.kwargs["reason"]


def _job_lines(name: str) -> list[str]:
    """One job of .gitlab-ci.yml as lines, with comment lines removed.

    The job runs to the next top-level key, whichever job that is. Comments are
    dropped so a comment naming a variable cannot stand in for the variable.
    """
    config = (Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text()
    lines = config.split(f"\n{name}:\n", 1)[1].splitlines()
    job = []
    for line in lines:
        if re.match(r"^[^\s#].*:", line):
            break
        job.append(line)
    assert job, f"could not locate the {name} job"
    return [line for line in job if not line.lstrip().startswith("#")]


def test_the_scheduled_run_includes_the_large_meeting_export_case() -> None:
    """The nightly tests job opts in, so the >6 MB export runs every night.

    The case has no exempting marker, so under `--no-skips` its skip would fail
    the night rather than pass it; opting in here is what keeps it in the run.
    """
    lines = [line.strip() for line in _job_lines("nightly_integ_tests")]
    assert 'LMA_TEST_LARGE_EXPORT: "1"' in lines
    assert any("make integ-tests-nightly" in line for line in lines)


def test_only_the_scheduled_tests_job_opts_in_to_the_large_export_case() -> None:
    """Other jobs, including the merge-request checks, leave it to the nightly."""
    config = (Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text()
    code = [line for line in config.splitlines() if not line.lstrip().startswith("#")]
    assert sum("LMA_TEST_LARGE_EXPORT" in line for line in code) == 1
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    for workflow in workflows.glob("*.yml"):
        assert "LMA_TEST_LARGE_EXPORT" not in workflow.read_text(), workflow.name


def test_the_meeting_archive_test_is_an_opt_in_optional_feature() -> None:
    """It needs LMA_TEST_MEETING_ARCHIVE=1, and writes a synthetic meeting of its own."""
    import test_meeting_archive

    names = [m.name for m in test_meeting_archive.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


def test_the_meeting_pack_test_is_an_opt_in_optional_feature() -> None:
    """It needs LMA_TEST_MEETING_PACK=1, a browser and the test user, and writes a meeting of its own."""
    import test_meeting_pack

    names = [m.name for m in test_meeting_pack.pytestmark]
    assert "optional_feature" in names, names
    assert "skipif" in names, names


class _FakeConfigurationStore:
    """The parts of lma_config.ConfigurationStore the consent override uses."""

    def __init__(self, body: dict, active: str | None = "custom") -> None:
        import meeting_consent_probe

        self.errors = meeting_consent_probe._lma_config()
        self.active = active
        self.body = body
        self.version = 1
        self.writes: list[str] = []
        # Called before the next write, to stand in for somebody else's save.
        self.before_next_write = None

    def active_profile_name(self, consistent_read: bool = False):
        return self.active

    def read_profile(self, name: str, consistent_read: bool = False):
        from types import SimpleNamespace

        assert name == self.active
        return SimpleNamespace(
            exists=True, body=json.loads(json.dumps(self.body)), version=self.version, metadata={}
        )

    def _write(self, kind: str, expected_version) -> None:
        if self.before_next_write:
            hook, self.before_next_write = self.before_next_write, None
            hook()
        if expected_version is not None and expected_version != self.version:
            raise self.errors.ConcurrentModification("moved on")
        self.version += 1
        self.writes.append(kind)

    def write_section(self, name, section, values, *, updated_by, expected_version, comment=None):
        self._write("section", expected_version)
        self.body[section] = dict(values)
        return self.version

    def write_profile(self, name, body, *, updated_by, expected_version, comment=None):
        self._write("profile", expected_version)
        self.body = dict(body)
        return self.version


def _override(store):
    import meeting_consent_probe

    return meeting_consent_probe.ConsentSettingsOverride(store=store)


def test_consent_override_removes_a_section_the_profile_did_not_have() -> None:
    store = _FakeConfigurationStore({"asr_engine": {"x": 1}})
    override = _override(store)
    override.save()
    override.apply(mode="opt_in", consentRule="owner_attests")
    assert store.body["meeting_consent"] == {"mode": "opt_in", "consentRule": "owner_attests"}
    override.apply(mode="notify")
    assert store.body["meeting_consent"] == {"mode": "notify"}
    override.restore()
    assert store.body == {"asr_engine": {"x": 1}}


def test_consent_override_puts_back_the_saved_section() -> None:
    saved = {"mode": "notify", "notifyNoticeText": "Recorded."}
    store = _FakeConfigurationStore({"meeting_consent": dict(saved)})
    override = _override(store)
    override.save()
    override.apply(mode="opt_in", consentRule="owner_attests")
    # The other keys of the saved section are kept while the test runs.
    assert store.body["meeting_consent"]["notifyNoticeText"] == "Recorded."
    override.restore()
    assert store.body == {"meeting_consent": saved}


def test_a_second_override_saved_on_the_first_ones_profile_puts_back_its_own_section() -> None:
    """test_stream_page_audio.py changes Recording and Meeting Consent in one run."""
    import meeting_consent_probe

    store = _FakeConfigurationStore({"recording": {"recordAudio": False}})
    recording = meeting_consent_probe.ConsentSettingsOverride(store=store, section="recording")
    consent = meeting_consent_probe.ConsentSettingsOverride(store=store, section="meeting_consent")
    recording.save()
    consent.save_on(recording.profile)
    assert consent.profile == recording.profile and consent.had_section is False
    recording.apply(recordAudio=True)
    consent.apply(mode="notify")
    assert store.body == {"recording": {"recordAudio": True}, "meeting_consent": {"mode": "notify"}}
    consent.restore()
    recording.restore()
    assert store.body == {"recording": {"recordAudio": False}}


def test_an_override_of_another_section_changes_only_that_section() -> None:
    """test_transcript_deletion.py overrides Retention with the same class."""
    import meeting_consent_probe

    store = _FakeConfigurationStore(
        {"retention": {"meetingRecordExpirationInDays": 30}, "meeting_consent": {"mode": "notify"}}
    )
    override = meeting_consent_probe.ConsentSettingsOverride(store=store, section="retention")
    override.save()
    override.apply(transcriptDeletionAfterSummary="immediately")
    assert store.body["retention"] == {
        "meetingRecordExpirationInDays": 30,
        "transcriptDeletionAfterSummary": "immediately",
    }
    assert store.body["meeting_consent"] == {"mode": "notify"}
    override.restore()
    assert store.body["retention"] == {"meetingRecordExpirationInDays": 30}


def test_consent_override_restore_keeps_other_sections_saved_meanwhile_and_retries() -> None:
    store = _FakeConfigurationStore({})
    override = _override(store)
    override.save()
    override.apply(mode="opt_in")

    def somebody_else_saves() -> None:
        store.body["chat_buttons"] = {"saved": "meanwhile"}
        store.version += 1

    store.before_next_write = somebody_else_saves
    override.restore()
    assert store.body == {"chat_buttons": {"saved": "meanwhile"}}
    assert store.writes == ["section", "profile"]


def test_consent_override_restore_is_a_no_op_unless_something_was_applied() -> None:
    store = _FakeConfigurationStore({"meeting_consent": {"mode": "off"}})
    override = _override(store)
    override.restore()
    override.save()
    override.restore()
    override.apply(mode="notify")
    override.restore()
    override.restore()
    assert store.writes == ["section", "profile"]
    assert store.body == {"meeting_consent": {"mode": "off"}}


def test_an_override_on_a_deployment_running_on_its_default_uses_a_temporary_profile() -> None:
    """The default profile is read-only, so the test works in a Custom copy of it."""
    store = _FakeConfigurationStore({}, active=None)
    from types import SimpleNamespace

    created: set = set()
    store.read_profile = lambda name, consistent_read=False: SimpleNamespace(
        exists=name in created, body={}, version=1 if name in created else 0, metadata={}
    )
    calls: list = []
    store.create_profile = lambda name, **_: calls.append(("create", name)) or created.add(name)
    store.activate_profile = lambda name, updated_by: calls.append(("activate", name)) or setattr(store, "active", name)
    store.delete_profile = lambda name, updated_by: calls.append(("delete", name))
    override = _override(store)
    override.save()
    assert calls == [("create", "integ-tests"), ("activate", "integ-tests")]
    assert override.profile == "integ-tests"
    override.apply(mode="opt_in")
    override.restore()
    assert calls[-2:] == [("activate", "default"), ("delete", "integ-tests")]


def _profiles_store(active: str, profiles: dict) -> tuple:
    """A fake store holding named profiles, recording activations and deletions.

    ``profiles`` maps a name to its metadata; a profile the override creates is
    added with the origin create_profile gives a copy.
    """
    from types import SimpleNamespace

    store = _FakeConfigurationStore({}, active=active)
    stored = {name: dict(metadata) for name, metadata in profiles.items()}
    calls: list = []

    def read_profile(name, consistent_read=False):
        exists = name in stored
        return SimpleNamespace(
            exists=exists, body={}, version=1 if exists else 0, metadata=stored.get(name, {})
        )

    def create_profile(name, *, copy_from=None, **_):
        calls.append(("create", name))
        stored[name] = {"ProfileOrigin": f"copied-from-{copy_from or 'default'}"}

    def activate_profile(name, updated_by):
        calls.append(("activate", name))
        store.active = name

    def delete_profile(name, updated_by):
        calls.append(("delete", name))
        stored.pop(name, None)

    store.read_profile = read_profile
    store.create_profile = create_profile
    store.activate_profile = activate_profile
    store.delete_profile = delete_profile
    return store, calls


@pytest.mark.parametrize(
    ("origin", "reactivated"),
    [
        ("copied-from-standard", "standard"),
        ("copied-from-default", "default"),
        # A profile it cannot trace back is replaced by the deployment's baseline.
        (None, "default"),
        ("copied-from-gone", "default"),
    ],
)
def test_a_temporary_profile_an_interrupted_run_left_active_is_put_back_first(
    origin, reactivated
) -> None:
    """The next run reactivates what it replaced, then works in a fresh copy of that."""
    import meeting_consent_probe

    left_over = {"ProfileOrigin": origin} if origin else {}
    store, calls = _profiles_store(
        "integ-tests",
        {"integ-tests": left_over, "standard": {"Managed": True}, "default": {"Managed": True}},
    )
    override = meeting_consent_probe.ConsentSettingsOverride(store=store, section="retention")
    override.save()
    assert calls == [
        ("activate", reactivated),
        ("delete", "integ-tests"),
        ("create", "integ-tests"),
        ("activate", "integ-tests"),
    ]
    override.apply(transcriptDeletionAfterSummary="immediately")
    override.restore()
    assert calls[-2:] == [("activate", reactivated), ("delete", "integ-tests")]
    assert store.active == reactivated


def test_an_operators_custom_profile_is_edited_in_place_not_replaced() -> None:
    """Only the override's own profile name is taken for a left-over one."""
    store, calls = _profiles_store("custom", {"custom": {"ProfileOrigin": "copied-from-default"}})
    override = _override(store)
    override.save()
    assert calls == []
    assert override.profile == "custom"


def test_the_stream_page_probe_opens_the_route_the_web_ui_serves_the_page_on() -> None:
    """An unknown route shows the meetings list, so the probe would wait for a toggle that never appears."""
    import stream_page_probe  # imports playwright only when a run starts

    constants = (
        Path(__file__).resolve().parents[1] / "lma-ai-stack" / "source" / "ui" / "src" / "routes" / "constants.js"
    ).read_text(encoding="utf-8")
    match = re.search(r"export const STREAM_AUDIO_PATH = '([^']+)';", constants)
    assert match, "STREAM_AUDIO_PATH is not defined in the UI's routes/constants.js"
    assert stream_page_probe.STREAM_PAGE_PATH == match.group(1)


def _key_frame_default(name: str) -> int:
    source = (
        Path(__file__).resolve().parents[1]
        / "lma-websocket-transcriber-stack" / "source" / "app" / "src" / "videokeyframes.ts"
    ).read_text(encoding="utf-8")
    match = re.search(rf"numberEnv\('{name}', ([0-9_]+)\)", source)
    assert match, f"{name} has no default in videokeyframes.ts"
    return int(match.group(1).replace("_", ""))


#: The longest gap between the key frames a streaming client's encoder emits,
#: each of which the transcriber samples (videokeyframes.ts). Set by the
#: clients, not the transcriber; the Stream page asks for one every 1.8 s.
KEY_FRAME_SAMPLE_MS = 2000


def test_the_stream_page_slides_change_too_rarely_to_make_the_screen_busy() -> None:
    """Slides that change sooner than KEYFRAME_BUSY_GAP_MS make the screen busy, and a busy slide is not reliably kept.

    The detector sees a slide change only at the next key frame sample, two
    seconds apart, so two detected changes can be up to one sample interval
    closer together than SLIDE_SECONDS: a slide has to outlast the busy gap by
    that interval as well.
    """
    import stream_page_probe  # imports playwright only when a run starts

    busy_gap = _key_frame_default("KEYFRAME_BUSY_GAP_MS")
    assert stream_page_probe.SLIDE_SECONDS * 1000 >= busy_gap + KEY_FRAME_SAMPLE_MS


def test_every_two_stream_page_slides_differ_by_more_than_the_detectors_pixel_delta() -> None:
    """Two slides whose grey levels are within the delta look like one slide to the detector."""
    import stream_page_probe  # imports playwright only when a run starts

    def grey(colour: str) -> float:  # the luma ffmpeg's format=gray keeps (BT.601)
        r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
        return 0.299 * r + 0.587 * g + 0.114 * b

    delta = _key_frame_default("KEYFRAME_PIXEL_DELTA")
    greys = [grey(c) for c in stream_page_probe.SLIDE_COLOURS]
    closest = min(abs(a - b) for i, a in enumerate(greys) for b in greys[i + 1:])
    # Three times the delta, for the encoder's and the scaler's rounding.
    assert closest > 3 * delta, greys


# ── the role access probe (test_role_access.py) ───────────────────────────────


def _role_probe():
    pytest.importorskip("graphql")
    import role_access_probe  # pylint: disable=import-outside-toplevel

    return role_access_probe


def test_the_role_probe_builds_a_valid_call_for_every_query_and_mutation() -> None:
    """A schema change the builder cannot follow fails here, not on a deployed stack."""
    from graphql import parse, validate  # pylint: disable=import-outside-toplevel

    role_probe = _role_probe()
    schema = role_probe.load_schema()
    operations = [
        op for op in role_probe.matrix_roles(role_probe.load_matrix()) if not op.startswith("Subscription.")
    ]
    assert len(operations) > 100
    invalid = {}
    for operation in operations:
        document, variables = role_probe.build_operation(schema, operation)
        errors = validate(schema, parse(document))
        if errors:
            invalid[operation] = [str(error) for error in errors]
        type_name, field_name = operation.split(".")
        required = [
            name for name, arg in schema.get_type(type_name).fields[field_name].args.items()
            if str(arg.type).endswith("!")
        ]
        assert sorted(variables) == sorted(required), operation
    assert not invalid, invalid


def test_the_role_probe_calls_every_operation_as_every_role_that_is_refused_it() -> None:
    role_probe = _role_probe()
    matrix = role_probe.load_matrix()
    calls = role_probe.plan_calls(matrix, role_probe.load_schema()).calls
    refused = {(op, role) for op, role, expect_refused in calls if expect_refused}
    for operation, admitted in role_probe.matrix_roles(matrix).items():
        if operation.startswith("Subscription."):
            continue
        for role in matrix["roles"]:
            assert ((operation, role) in refused) == (role not in admitted), (operation, role)
    # Every Query and Mutation is refused to a Participant.
    assert {op for op, role in refused if role == "Participant"} == {
        op for op in role_probe.matrix_roles(matrix) if not op.startswith("Subscription.")
    } - {op for op, roles in role_probe.matrix_roles(matrix).items() if "Participant" in roles}


def test_the_role_probe_never_calls_a_mutation_as_a_role_it_admits() -> None:
    role_probe = _role_probe()
    calls = role_probe.plan_calls(role_probe.load_matrix(), role_probe.load_schema()).calls
    assert not [c for c in calls if c[0].startswith("Mutation.") and not c[2]]


def test_the_role_probe_recognises_only_the_field_refusal_as_a_refusal() -> None:
    role_probe = _role_probe()
    refusal = {
        "data": {"getCall": None},
        "errors": [{"errorType": "Unauthorized", "message": "Not Authorized to access getCall on type Query"}],
    }
    assert role_probe.refused_at_field(refusal, "Query.getCall")
    assert not role_probe.refused_at_field(refusal, "Query.listUsers")
    assert not role_probe.refused_at_field({"data": {"getCall": None}}, "Query.getCall")
    assert not role_probe.refused_at_field(
        {"errors": [{"errorType": "Lambda:Unhandled", "message": "Unauthorized: Only Admin users"}]},
        "Mutation.createUser",
    )
    assert not role_probe.refused_at_field(None, "Query.getCall")


def test_the_participant_page_probe_opens_the_route_the_web_ui_serves_shared_meetings_on() -> None:
    import participant_page_probe  # imports playwright only when a run starts

    constants = (
        Path(__file__).resolve().parents[1] / "lma-ai-stack" / "source" / "ui" / "src" / "routes" / "constants.js"
    ).read_text(encoding="utf-8")
    match = re.search(r"export const SHARED_MEETINGS_PATH = '([^']+)';", constants)
    assert match, "SHARED_MEETINGS_PATH is not defined in the UI's routes/constants.js"
    assert participant_page_probe.SHARED_MEETINGS_PATH == match.group(1)
    assert (
        participant_page_probe.shared_meeting_url("https://d.example/", "Weekly sync+1")
        == "https://d.example/#/shared-meetings/Weekly%20sync%2B1"
    )


def test_the_participant_page_probe_names_each_graphql_operation_the_page_sent() -> None:
    from participant_page_probe import operation_name

    def body(query: str) -> str:
        return json.dumps({"query": query, "variables": {}})

    assert (
        operation_name(body("query GetParticipantMeeting($CallId: ID!) {\n getParticipantMeeting(CallId: $CallId) { CallId } }"))
        == "getParticipantMeeting"
    )
    assert (
        operation_name(body("mutation SendChatMessage($input: SendChatMessageInput!) { sendChatMessage(input: $input) { MessageId } }"))
        == "sendChatMessage"
    )
    assert (
        operation_name(body("query Q($d: ID!) { default: getChatButtonConfig(ChatButtonConfigId: $d) { ChatButtonConfigId } }"))
        == "getChatButtonConfig"
    )
    assert operation_name(body("\n  query ListInstalledMCPServers {\n    listInstalledMCPServers { ServerId }\n  }")) == "listInstalledMCPServers"
    assert operation_name("not json") is None
    assert operation_name(None) is None
    # The REST API: the field is the last part of the path, whatever the body holds.
    api = "https://abc.execute-api.us-east-1.amazonaws.com/prod"
    assert operation_name('{"arguments": {}}', f"{api}/op/getParticipantMeeting") == "getParticipantMeeting"
    assert operation_name(None, f"{api}/op/changesSince") == "changesSince"
    assert operation_name('{"arguments": {}}', "https://d.example/runtime-config.json") is None


def test_the_realtime_mode_reaches_the_page_before_its_scripts(monkeypatch) -> None:
    import ui_browser

    class Context:
        scripts: list = []

        def add_init_script(self, script):
            self.scripts.append(script)

    class Browser:
        def new_context(self, **kwargs):
            self.kwargs = kwargs
            return Context()

    monkeypatch.delenv("LMA_REALTIME_MODE", raising=False)
    browser = Browser()
    assert ui_browser.new_context(browser, viewport={"width": 1}).scripts == []
    assert browser.kwargs == {"viewport": {"width": 1}}
    monkeypatch.setenv("LMA_REALTIME_MODE", "poll")
    Context.scripts = []
    (script,) = ui_browser.new_context(browser).scripts
    assert "localStorage.setItem(\"lma.realtimeMode\", \"poll\")" in script
    monkeypatch.setenv("LMA_REALTIME_MODE", "sometimes")
    with pytest.raises(ValueError):
        ui_browser.realtime_mode()


def test_a_rest_answer_is_read_in_the_graphql_shape() -> None:
    import lma_api_http as h

    root = h._root("query Q($c: ID!) { getCall(CallId: $c) { CallId Owner } }", {"c": "c-1"})
    assert root.name == "getCall" and root.arguments == {"CallId": "c-1"}
    # A value: reduced to the document's selection.
    assert h.graphql_shaped(200, {"CallId": "c-1", "Owner": "o", "Status": "s"}, root) == (
        200,
        {"data": {"getCall": {"CallId": "c-1", "Owner": "o"}}},
    )
    # A field's error: status 200 and the field null.
    refused = [{"errorType": "Unauthorized", "message": "Not Authorized to access getCall on type Query"}]
    assert h.graphql_shaped(403, {"errors": refused}, root) == (200, {"data": {"getCall": None}, "errors": refused})
    # API Gateway refusing the request: its status, and no data.
    status, body = h.graphql_shaped(401, {"message": "Unauthorized"}, root)
    assert status == 401 and "data" not in body
    assert body["errors"][0]["errorType"] == "UnauthorizedException"
    assert h.is_rest_url("https://abc.execute-api.us-gov-west-1.amazonaws.com/prod")


def test_the_probes_call_the_rest_api() -> None:
    import lma_api_http as h

    outputs = {
        "ApiBaseUrl": "https://r.execute-api.us-east-1.amazonaws.com/prod/",
        "RealtimeUrl": "wss://w.execute-api.us-east-1.amazonaws.com/live",
    }
    assert h.api_url(outputs) == "https://r.execute-api.us-east-1.amazonaws.com/prod"
    assert h.realtime_url(outputs) == "wss://w.execute-api.us-east-1.amazonaws.com/live"
    assert h.api_url({}) is None
    with pytest.raises(ValueError):
        h.graphql_call("https://a.example.com/graphql", "query { listUsers { Username } }")


def test_the_realtime_subscriber_reads_the_field_and_arguments_from_the_document() -> None:
    import asyncio

    import realtime_client as rt

    class Connection:
        def __init__(self):
            self.frames = []
            self.sent = []

        async def subscribe(self, sub_id, field, args):
            self.sent.append((sub_id, field, args))
            self.frames += [
                {"type": "data", "id": "other", "data": {"x": 1}},
                {"type": "ack", "id": sub_id, "cursor": "c"},
                {"type": "data", "id": sub_id, "batch": [{"seq": "1", "data": {"Token": "a"}}, {"data": {"Token": "b"}}]},
            ]
            return {"type": "ack", "id": sub_id, "cursor": "c"}

    subscriber = rt.Subscriber("wss://x", "token", "owner")
    subscriber.connection = Connection()
    document = "subscription ($c: ID!, $m: ID!) { onAddChatToken(CallId: $c, MessageId: $m) { Token } }"
    asyncio.run(subscriber.start("tokens", document, {"c": "c-1", "m": "m-1"}))
    assert subscriber.connection.sent == [("tokens", "onAddChatToken", {"CallId": "c-1", "MessageId": "m-1"})]
    assert subscriber.received == {"tokens": [{"Token": "a"}, {"Token": "b"}]}
    with pytest.raises(ValueError):
        asyncio.run(subscriber.start("q", "query { getCall(CallId: \"c\") { CallId } }"))


# ── deleting the meetings a run made (meeting_cleanup) ──────────────────────


class _FakeTable:
    """The meetings table and its list index, in DynamoDB's JSON, for meeting_cleanup."""

    def __init__(self, items=()):
        self.items = {(i["PK"]["S"], i["SK"]["S"]): i for i in items}
        self.deleted: list[tuple[str, str]] = []
        # Rows the index still lists after the table dropped them (it lags the table).
        self.index_lag: list[dict] = []

    def add(self, *items: dict) -> None:
        self.items.update({(i["PK"]["S"], i["SK"]["S"]): i for i in items})

    def get_item(self, TableName, Key, ConsistentRead=False):  # noqa: N803 - boto3's names
        item = self.items.get((Key["PK"]["S"], Key["SK"]["S"]))
        return {"Item": item} if item else {}

    def delete_item(self, TableName, Key):  # noqa: N803
        self.deleted.append((Key["PK"]["S"], Key["SK"]["S"]))
        self.items.pop((Key["PK"]["S"], Key["SK"]["S"]), None)

    def query(self, **kwargs):
        values = kwargs["ExpressionAttributeValues"]
        if kwargs.get("IndexName"):
            rows = [i for i in self.items.values() if i.get("ItemType", {}).get("S") == values[":type"]["S"]]
            rows += self.index_lag
            if ":sk" in values:
                rows = [i for i in rows if i["SK"]["S"] == values[":sk"]["S"]]
        else:
            rows = [i for i in self.items.values() if i["PK"]["S"] == values[":pk"]["S"]]
        return {"Items": [dict(r) for r in rows]}


class _FakeLambda:
    """The meeting controls function's deleteMeetings, as far as the table goes."""

    DELETED = "Meetings deleted successfully"

    def __init__(self, table: _FakeTable):
        self.table = table
        self.result = self.DELETED
        self.events: list[dict] = []

    def invoke(self, FunctionName, InvocationType, Payload):  # noqa: N803
        import io  # pylint: disable=import-outside-toplevel

        event = json.loads(Payload)
        self.events.append(event)
        if self.result == self.DELETED:
            for call in event["arguments"]["input"]["Calls"]:
                cid = call["CallId"]
                for key in list(self.table.items):
                    if key[0] in (f"c#{cid}", f"trs#{cid}") or key == (call["ListPK"], call["ListSK"]):
                        self.table.items.pop(key)
        return {"Payload": io.BytesIO(json.dumps({"Result": self.result}).encode())}


def _meeting_items(call_id: str, created_at: str, owner: str = "owner@example.com") -> list[dict]:
    """A meeting's record, its list row and a transcript item, as createCall and the processor write them."""
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    record = {
        "PK": {"S": f"c#{call_id}"},
        "SK": {"S": f"c#{call_id}"},
        "CreatedAt": {"S": created_at},
        "Owner": {"S": owner},
    }
    listed = {**meeting_cleanup.list_row_key(call_id, created_at), "CallId": {"S": call_id}, "ItemType": {"S": "call"}}
    return [record, listed, {"PK": {"S": f"trs#{call_id}"}, "SK": {"S": "s#1"}}]


def _own_run_state(monkeypatch, meeting_cleanup) -> None:
    """Fresh tracking state for one test, the session's own put back afterwards.

    These tests share a session with the live suites in a full run, whose
    tracked CallIds and failures the end-of-run check still has to see.
    """
    monkeypatch.setattr(meeting_cleanup, "_TRACKED", set())
    monkeypatch.setattr(meeting_cleanup, "_FAILURES", [])
    monkeypatch.setattr(meeting_cleanup, "_TARGETS", {})


@pytest.fixture
def cleanup_target(monkeypatch):
    """meeting_cleanup with its stack lookup replaced by fakes, and a run state of its own."""
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    _own_run_state(monkeypatch, meeting_cleanup)
    table = _FakeTable()
    lam = _FakeLambda(table)
    target = meeting_cleanup.Target("stack", "table", "stack-MeetingControlsLambda-img", table, lam)
    monkeypatch.setattr(meeting_cleanup, "target", lambda *args, **kwargs: target)
    return meeting_cleanup, table, lam


def test_the_plumbing_tests_leave_the_sessions_tracked_meetings_in_place(monkeypatch) -> None:
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    before = meeting_cleanup._TRACKED
    with monkeypatch.context() as patch:
        _own_run_state(patch, meeting_cleanup)
        meeting_cleanup.track("made-in-a-plumbing-test")
    assert meeting_cleanup._TRACKED is before
    assert "made-in-a-plumbing-test" not in meeting_cleanup.tracked()


def test_the_list_row_key_is_the_one_create_call_writes() -> None:
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    # Six shards a day: hour 13 is shard 03; the date and hour are read from the string.
    assert meeting_cleanup.list_row_key("m 1", "2026-11-29T13:05:00.000Z") == {
        "PK": {"S": "cls#2026-11-29#s#03"},
        "SK": {"S": "ts#2026-11-29T13:05:00.000Z#id#m 1"},
    }
    assert meeting_cleanup.list_row_key("m", "2026-11-29T03:59:59+00:00")["PK"] == {"S": "cls#2026-11-29#s#00"}


def test_a_stored_meeting_is_deleted_through_delete_meetings_with_its_list_row(cleanup_target) -> None:
    meeting_cleanup, table, lam = cleanup_target
    table.add(*_meeting_items("m1", "2026-11-29T13:05:00Z"))

    assert meeting_cleanup.delete_meeting("stack", "m1") is True

    [event] = lam.events
    assert event["info"]["fieldName"] == "deleteMeetings"
    assert event["identity"] == {"username": "owner@example.com", "groups": ["Admin"]}
    assert event["arguments"]["input"]["Calls"] == [
        {"CallId": "m1", "ListPK": "cls#2026-11-29#s#03", "ListSK": "ts#2026-11-29T13:05:00Z#id#m1"}
    ]
    assert table.items == {}
    assert "m1" in meeting_cleanup.tracked()
    assert meeting_cleanup.failures() == []


def test_a_list_row_written_under_another_created_at_is_found_and_deleted(cleanup_target) -> None:
    meeting_cleanup, table, lam = cleanup_target
    record, _listed, segment = _meeting_items("m2", "2026-11-29T13:05:00Z")
    # The list row a test wrote with a CreatedAt other than the record's.
    other = {**meeting_cleanup.list_row_key("m2", "2026-11-29T01:00:00Z"), "CallId": {"S": "m2"}, "ItemType": {"S": "call"}}
    table.add(record, other, segment)

    assert meeting_cleanup.delete_meeting("stack", "m2") is True
    assert lam.events[0]["arguments"]["input"]["Calls"][0]["ListPK"] == "cls#2026-11-29#s#00"
    assert table.items == {}


def test_what_is_left_of_a_meeting_without_its_record_is_deleted_by_key(cleanup_target) -> None:
    meeting_cleanup, table, lam = cleanup_target
    table.add(*_meeting_items("m3", "2026-11-29T13:05:00Z")[1:])  # the list row and a transcript item

    assert meeting_cleanup.delete_meeting("stack", "m3", created_at="2026-11-29T13:05:00Z") is True
    assert lam.events == []
    assert table.items == {}


def test_a_meeting_already_deleted_is_not_looked_for_across_the_whole_index(cleanup_target) -> None:
    meeting_cleanup, table, lam = cleanup_target
    scans = []
    query = table.query

    def counting_query(**kwargs):
        if "IndexName" in kwargs and ":sk" not in kwargs["ExpressionAttributeValues"]:
            scans.append(kwargs)
        return query(**kwargs)

    table.query = counting_query

    assert meeting_cleanup.delete_meeting("stack", "gone", created_at="2026-11-29T13:05:00Z") is True
    assert scans == []
    assert lam.events == []


def test_a_delete_the_function_refuses_is_recorded_rather_than_raised(cleanup_target) -> None:
    meeting_cleanup, table, lam = cleanup_target
    lam.result = "You don't have permission to share or delete one or more of the requested calls"
    table.add(*_meeting_items("m4", "2026-11-29T13:05:00Z"))

    assert meeting_cleanup.delete_meeting("stack", "m4") is False
    assert len(meeting_cleanup.failures()) == 1
    assert "m4" in meeting_cleanup.failures()[0]
    with pytest.raises(meeting_cleanup.MeetingCleanupError):
        meeting_cleanup.delete_meeting("stack", "m4", strict=True)


def test_the_run_check_removes_and_reports_only_the_runs_own_orphaned_list_rows(cleanup_target) -> None:
    meeting_cleanup, table, _lam = cleanup_target
    ours = _meeting_items("ours", "2026-11-29T13:05:00Z")[1]
    theirs = _meeting_items("theirs", "2026-11-29T13:06:00Z")[1]
    kept = _meeting_items("kept", "2026-11-29T13:07:00Z")[:2]
    table.add(ours, theirs, *kept)
    # A row the table no longer holds, still listed by the index: not an orphan.
    table.index_lag.append(_meeting_items("lagging", "2026-11-29T13:08:00Z")[1])
    for call_id in ("ours", "kept", "lagging"):
        meeting_cleanup.track(call_id)

    problems = meeting_cleanup.check_run("stack")

    assert len(problems) == 1
    assert "of ours points at a meeting record that does not exist" in problems[0]
    assert table.deleted == [(ours["PK"]["S"], ours["SK"]["S"])]
    assert (theirs["PK"]["S"], theirs["SK"]["S"]) in table.items


def test_the_run_check_reads_nothing_when_the_run_tracked_nothing(monkeypatch) -> None:
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    _own_run_state(monkeypatch, meeting_cleanup)

    def no_stack(*args, **kwargs):
        raise AssertionError("the check looked up the stack")

    monkeypatch.setattr(meeting_cleanup, "target", no_stack)
    assert meeting_cleanup.check_run("stack") == []


# ── shards: the scheduled run splits the suite across jobs ───────────────────


def test_every_file_is_placed_in_exactly_one_shard() -> None:
    files = [f"test_{i:02d}.py" for i in range(40)]
    weights = {f: float(i * 7 % 50) for i, f in enumerate(files)}
    placed = shard.assign(files, 3, weights)
    assert sorted(placed) == sorted(files)
    assert set(placed.values()) == {1, 2, 3}


def test_the_shard_assignment_does_not_depend_on_collection_order() -> None:
    """Each shard job computes the assignment on its own, so all must agree."""
    files = [f"test_{i:02d}.py" for i in range(25)]
    weights = {f: float(i % 6) for i, f in enumerate(files)}
    assert shard.assign(files, 2, weights) == shard.assign(list(reversed(files)), 2, weights)


def test_shards_are_balanced_by_the_recorded_times() -> None:
    weights = {"test_long.py": 900.0, "test_a.py": 300.0, "test_b.py": 300.0, "test_c.py": 300.0}
    placed = shard.assign(sorted(weights), 2, weights)
    assert placed["test_long.py"] != placed["test_a.py"]
    assert placed["test_a.py"] == placed["test_b.py"] == placed["test_c.py"]


def test_a_file_without_a_recorded_time_counts_as_the_median_file() -> None:
    weights = {"test_a.py": 10.0, "test_b.py": 20.0, "test_c.py": 600.0}
    placed = shard.assign([*weights, "test_new.py"], 2, weights)
    # test_c alone on one shard; the new file (20 s) joins the light one.
    assert placed["test_new.py"] == placed["test_a.py"] != placed["test_c.py"]


@pytest.mark.parametrize("value", ["2", "0/2", "3/2", "1/0", "a/b"])
def test_a_malformed_shard_value_is_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        shard.parse_shard(value)


def test_the_recorded_times_are_read_per_file_from_a_junit_report(tmp_path: Path) -> None:
    report = tmp_path / "integ-tests-report-1.xml"
    report.write_text(
        '<testsuites><testsuite tests="3">'
        '<testcase classname="test_a" name="test_one" time="2.5"/>'
        '<testcase classname="test_a" name="test_two" time="1.5"/>'
        '<testcase classname="test_b" name="test_three" time="9"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert shard.weights_from_reports([report]) == {"test_a.py": 4.0, "test_b.py": 9.0}


def test_the_committed_shard_weights_name_only_files_that_exist() -> None:
    here = Path(__file__).resolve().parent
    for name in shard.load_weights():
        assert (here / name).is_file(), f"shard_weights.json names {name}, which does not exist"


def test_the_shard_option_keeps_only_that_shards_files(tmp_path: Path) -> None:
    """Through conftest's hook: the shards together run every test, once."""
    import subprocess  # pylint: disable=import-outside-toplevel

    here = Path(__file__).resolve().parent
    (tmp_path / "conftest.py").write_text((here / "conftest.py").read_text(encoding="utf-8"))
    for name in ("test_x", "test_y", "test_z"):
        body = "def test_one():\n    pass\n\n\ndef test_two():\n    pass\n"
        (tmp_path / f"{name}.py").write_text(body)
    path = os.pathsep.join([str(here), os.environ.get("PYTHONPATH", "")])
    env = {**os.environ, "PYTHONPATH": path}
    ran: list[str] = []
    for index in (1, 2):
        result = subprocess.run(
            [
                sys.executable, "-m", "pytest", str(tmp_path), "--shard", f"{index}/2", "-v",
                "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            cwd=tmp_path,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        ran += [line.split("::")[0] for line in result.stdout.splitlines() if " PASSED" in line]
    assert sorted(ran) == sorted(["test_x.py", "test_y.py", "test_z.py"] * 2)


def test_a_missing_shard_report_is_named_and_the_rest_are_counted(tmp_path: Path) -> None:
    present = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    absent = junit_summary.parse_report(tmp_path / "integ-tests-report-2.xml")
    merged = junit_summary.merge_reports([present, absent])
    assert merged.problem is None
    payload = junit_summary.build_payload(merged, status="failed", job_url="", commit="abc")
    assert "failed at tests (shard 2)" in payload["status"]
    assert "0 failed / 3 passed" in payload["status"]
    assert "• shard 2 — no test report" in payload["summary"]


def test_a_green_status_over_a_missing_shard_report_is_flagged(tmp_path: Path) -> None:
    present = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    absent = junit_summary.parse_report(tmp_path / "integ-tests-report-2.xml")
    merged = junit_summary.merge_reports([present, absent])
    payload = junit_summary.build_payload(merged, status="success", job_url="", commit="abc")
    assert payload["status"].startswith("⚠️ LMA nightly passed, but its report does not")


def test_shard_reports_are_summed_into_one_run(tmp_path: Path, capsys) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    a = _write(one, _PASSING_REPORT)
    b = _write(two, _FAILING_REPORT)
    assert junit_summary.main(["--report", str(a), str(b), "--status", "failed"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "failed at tests (shard 2)" in payload["status"]
    assert "2 failed / 5 passed" in payload["status"]
    assert "Ran: publish, deploy, tests (2 shards)" in payload["summary"]
    assert "• test_ws_stream_transcribes_to_meeting" in payload["summary"]


def test_every_shard_is_named_by_the_report_job() -> None:
    """parallel: on the shards, the shard count and the report lists must agree."""
    tests = [line.strip() for line in _job_lines("nightly_integ_tests")]
    (parallel,) = [line for line in tests if line.startswith("parallel:")]
    shards = int(parallel.split(":", 1)[1])
    report = [line.strip() for line in _job_lines("nightly_integ_report")]
    assert f'NIGHTLY_TEST_SHARDS: "{shards}"' in report
    expected = " ".join(f"integ-tests-report-{i}.xml" for i in range(1, shards + 1))
    assert f"NIGHTLY_REPORTS: {expected}" in report
    agents = " ".join(f"triage-report-{i}.txt" for i in range(1, shards + 1))
    assert f"NIGHTLY_AGENT_REPORTS: {agents}" in report


def test_only_the_report_job_posts_the_test_result() -> None:
    tests = [line.strip() for line in _job_lines("nightly_integ_tests")]
    assert "NIGHTLY_POST_WHEN: never" in tests
    assert "allow_failure: true" in tests
    report = [line.strip() for line in _job_lines("nightly_integ_report")]
    assert "NIGHTLY_POST_WHEN: always" in report
    assert "after_script: *nightly_slack_post" in report


def _minutes(value: str) -> int:
    match = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?", value.strip())
    assert match and any(match.groups()), value
    return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)


@pytest.mark.parametrize(
    "job", ["nightly_publish", "nightly_deploy", "nightly_integ_tests", "nightly_integ_report"]
)
def test_each_nightly_job_stops_its_script_before_its_timeout(job: str) -> None:
    """A job killed at its timeout never runs its after_script, so it posts nothing."""
    lines = [line.strip() for line in _job_lines(job)]
    (timeout,) = [line.split(":", 1)[1] for line in lines if line.startswith("timeout:")]
    (script,) = [
        line.split(":", 1)[1] for line in lines if line.startswith("RUNNER_SCRIPT_TIMEOUT:")
    ]
    assert _minutes(timeout) - _minutes(script) >= 5, (job, timeout, script)
    # And the job's whole hour stays inside the one-hour credentials.
    assert _minutes(timeout) < 60


# ── opt-in cases the nightly runs ─────────────────────────────────────────

#: Markers whose skip --no-skips leaves a skip (conftest._is_deselected_by_marker).
_EXEMPT_MARKERS = {"live", "optional_feature", "external_meeting"}


def _opt_in_cases() -> list[tuple[str, str]]:
    """Each (test, LMA_TEST_* variable) a ``skipif`` holds back unless the variable is set.

    Only cases --no-skips would fail: one under an exempt marker, on the test or
    its module, stays a skip and so needs nothing from the nightly.
    """
    import ast  # pylint: disable=import-outside-toplevel

    found = []
    for path in sorted(Path(__file__).resolve().parent.glob("test_*.py")):
        tree = ast.parse(path.read_text())
        module_marks: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                getattr(target, "id", "") == "pytestmark" for target in node.targets
            ):
                module_marks |= set(re.findall(r"mark\.(\w+)", ast.unparse(node)))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.FunctionDef) and node.name.startswith("test_")):
                continue
            decorators = [ast.unparse(d) for d in node.decorator_list]
            marks = module_marks | {m for d in decorators for m in re.findall(r"mark\.(\w+)", d)}
            if marks & _EXEMPT_MARKERS:
                continue
            for decorator in decorators:
                if "skipif" in decorator:
                    for variable in re.findall(r"LMA_TEST_[A-Z0-9_]+", decorator):
                        found.append((f"{path.name}::{node.name}", variable))
    return found


def test_the_opt_in_cases_are_found() -> None:
    """The scan below is not vacuous: it sees the opt-in cases known today."""
    variables = {variable for _, variable in _opt_in_cases()}
    assert {"LMA_TEST_LARGE_EXPORT", "LMA_TEST_PLAYBOOK_DEFAULT"} <= variables


def test_the_nightly_turns_on_every_opt_in_case_it_would_otherwise_fail() -> None:
    """An opt-in case with no exempt marker fails the nightly under --no-skips
    unless the shards set its variable. Set it on nightly_integ_tests, or mark the
    test ``optional_feature`` when the nightly stack cannot run it."""
    shard_job = {line.strip() for line in _job_lines("nightly_integ_tests")}
    missing = sorted(
        {
            f"{test} needs {variable}"
            for test, variable in _opt_in_cases()
            if f'{variable}: "1"' not in shard_job
        }
    )
    assert not missing, missing


# ── the note about the commit tested ──────────────────────────────────────

_NOW = 1_800_000_000.0
_HOUR = 3600


def test_a_current_commit_has_no_note() -> None:
    assert upstream_note.lag_note("a" * 40, "a" * 40, [], tested_on_upstream=True, now=_NOW) == ""


def test_commits_merged_within_the_lag_have_no_note() -> None:
    times = [int(_NOW - 3 * _HOUR), int(_NOW - _HOUR)]
    assert upstream_note.lag_note("a" * 40, "b" * 40, times, tested_on_upstream=True, now=_NOW) == ""


def test_a_tested_commit_days_behind_is_named_with_the_count_and_age() -> None:
    times = [int(_NOW - 7 * 24 * _HOUR)] + [int(_NOW - _HOUR)] * 124
    note = upstream_note.lag_note("a" * 40, "b" * 40, times, tested_on_upstream=True, now=_NOW)
    assert "aaaaaaaa" in note and "bbbbbbbb" in note
    assert "125 commits ahead" in note
    assert "7 days old" in note


def test_a_tested_commit_off_the_public_develop_is_named() -> None:
    note = upstream_note.lag_note("a" * 40, "b" * 40, [], tested_on_upstream=False, now=_NOW)
    assert "not on the public develop" in note


def test_an_unreadable_upstream_writes_an_empty_note(tmp_path: Path) -> None:
    out = tmp_path / "upstream-note.txt"
    with mock.patch.object(upstream_note, "read_upstream", return_value=None):
        assert upstream_note.main(["--tested", "a" * 40, "--out", str(out)]) == 0
    assert out.read_text() == ""


def test_the_note_is_shown_under_the_counts(tmp_path: Path) -> None:
    report = junit_summary.parse_report(_write(tmp_path, _PASSING_REPORT))
    summary = junit_summary.build_summary(report, note="⚠️ This run tested old code")
    lines = summary.splitlines()
    assert lines[0].startswith("Ran: publish, deploy, tests")
    assert lines[1] == "⚠️ This run tested old code"


def test_the_report_job_writes_the_note_and_the_post_reads_it() -> None:
    report = "\n".join(_job_lines("nightly_integ_report"))
    assert "integ-tests/upstream_note.py" in report
    assert "--out upstream-note.txt" in report
    config = (Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text()
    assert "--note upstream-note.txt" in config


# ── failures grouped by kind ──────────────────────────────────────────────

_MIXED_REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="2" skipped="0" tests="4" time="60.0">
    <testcase classname="t" name="test_ok" time="1.0"/>
    <testcase classname="t" name="test_env" time="0.0">
      <properties><property name="lma_failure_kind" value="environment"/></properties>
      <error message="failed on setup with &quot;skipped under --no-skips, which this run forbids&quot;"/>
    </testcase>
    <testcase classname="t" name="test_meet" time="9.0">
      <properties><property name="lma_failure_kind" value="external"/></properties>
      <failure message="AssertionError: the VP did not join"/>
    </testcase>
    <testcase classname="t" name="test_lma" time="2.0">
      <failure message="AssertionError: real"/>
    </testcase>
  </testsuite>
</testsuites>
"""


def test_failures_are_listed_lma_first_then_run_setup_then_platform(tmp_path: Path) -> None:
    report = junit_summary.parse_report(_write(tmp_path, _MIXED_REPORT))
    summary = junit_summary.build_summary(report, ok=False)
    bullets = [line for line in summary.splitlines() if line.startswith("•")]
    assert bullets[0].startswith("• test_lma — real")
    assert bullets[1].startswith("• test_env — ") and bullets[1].endswith("[run setup]")
    assert bullets[2].startswith("• test_meet — the VP did not join") and bullets[2].endswith(
        "[meeting platform]"
    )


def test_a_night_with_no_lma_failure_says_so_in_the_headline(tmp_path: Path) -> None:
    body = _MIXED_REPORT.replace(
        '<testcase classname="t" name="test_lma" time="2.0">\n      <failure message="AssertionError: real"/>\n    </testcase>',
        '<testcase classname="t" name="test_lma" time="2.0"/>',
    )
    report = junit_summary.parse_report(_write(tmp_path, body))
    payload = junit_summary.build_payload(report, status="failed", job_url="", commit="abc")
    assert "(run setup or meeting platform only)" in payload["status"]


def test_a_night_with_an_lma_failure_keeps_the_plain_headline(tmp_path: Path) -> None:
    report = junit_summary.parse_report(_write(tmp_path, _MIXED_REPORT))
    payload = junit_summary.build_payload(report, status="failed", job_url="", commit="abc")
    assert payload["status"] == "❌ LMA nightly failed at tests — abc · 3 failed / 1 passed"


def test_a_report_with_only_lma_failures_has_no_group_tags(tmp_path: Path) -> None:
    report = junit_summary.parse_report(_write(tmp_path, _FAILING_REPORT))
    summary = junit_summary.build_summary(report, ok=False)
    assert "[run setup]" not in summary and "[meeting platform]" not in summary


def test_a_rewritten_skip_without_the_property_is_still_run_setup(tmp_path: Path) -> None:
    body = _MIXED_REPORT.replace(
        '<properties><property name="lma_failure_kind" value="environment"/></properties>', ""
    )
    report = junit_summary.parse_report(_write(tmp_path, body))
    (env,) = [failure for failure in report.detail if failure.name == "test_env"]
    assert env.group == "environment"


def test_the_conftest_tags_run_setup_and_only_marked_meeting_joins(tmp_path: Path) -> None:
    """Through the real conftest hook: the JUnit report carries the kinds.

    An ``external_meeting`` test's failure is LMA's unless the test marks it.
    """
    import subprocess  # pylint: disable=import-outside-toplevel

    here = Path(__file__).resolve().parent
    for name in ("conftest.py", "pytest.ini"):
        (tmp_path / name).write_text((here / name).read_text(encoding="utf-8"))
    (tmp_path / "test_kinds.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.skipif(True, reason='opt-in')\ndef test_env():\n    pass\n\n"
        "import failure_kind\n\n"
        "@pytest.fixture\ndef gap():\n    raise failure_kind.RunSetupGap('no secret')\n\n"
        "def test_gap(gap):\n    pass\n\n"
        "@pytest.mark.external_meeting\ndef test_ext(request):\n"
        "    failure_kind.mark(request.node, 'external')\n    assert False\n\n"
        "@pytest.mark.external_meeting\ndef test_meeting_lma():\n    assert False\n\n"
        "def test_lma():\n    assert False\n"
    )
    xml = tmp_path / "r.xml"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(here), os.environ.get("PYTHONPATH", "")])}
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", str(tmp_path), "--no-skips", "--stack-name", "x",
            f"--junit-xml={xml}", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=tmp_path,
    )
    report = junit_summary.parse_report(xml)
    groups = {failure.name: failure.group for failure in report.detail}
    assert groups == {
        "test_env": "environment",
        "test_gap": "environment",
        "test_ext": "external",
        "test_meeting_lma": "lma",
        "test_lma": "lma",
    }, proc.stdout + proc.stderr


def test_failures_past_the_cap_are_counted_lma_first(tmp_path: Path) -> None:
    cases = "".join(
        f'<testcase classname="t" name="test_lma_{i}"><failure message="x"/></testcase>'
        for i in range(10)
    )
    cases += (
        '<testcase classname="t" name="test_env"><properties>'
        '<property name="lma_failure_kind" value="environment"/></properties>'
        '<error message="skipped under --no-skips"/></testcase>'
    )
    body = f'<testsuites><testsuite name="p" tests="11" failures="10" errors="1">{cases}</testsuite></testsuites>'
    report = junit_summary.parse_report(_write(tmp_path, body))
    summary = junit_summary.build_summary(report, ok=False)
    bullets = [line for line in summary.splitlines() if line.startswith("•")]
    assert bullets == [
        "• test_lma_0 — x",
        "• test_lma_1 — x",
        "• +9 more (1 run setup) — see the test report",
    ]
    assert "(1 unexpected)" in summary


def test_a_meet_vp_failure_is_marked_external_only_when_every_attempt_ended_cleanly() -> None:
    source = (Path(__file__).resolve().parent / "test_meet_end_to_end.py").read_text()
    guard = source.split('failure_kind.mark(request.node, "external")', 1)[0].rsplit("if not meeting", 1)[1]
    assert '"left without joining (ENDED)"' in guard and '"left without joining (COMPLETED)"' in guard
    assert "(FAILED)" not in guard


# ── develop from the public repository ────────────────────────────────────


def test_the_develop_sync_runs_only_from_its_own_schedule() -> None:
    lines = [line.strip() for line in _job_lines("sync_develop")]
    assert '- if: $CI_PIPELINE_SOURCE == "schedule" && $SYNC_DEVELOP == "true"' in lines
    assert "- python3 scripts/ci/sync_develop.py --push-url \"$PUSH_URL\"" in lines


def test_no_other_job_joins_the_develop_sync_schedule() -> None:
    """Every other job a schedule can start names its own schedule variable."""
    import yaml  # pylint: disable=import-outside-toplevel

    config = yaml.safe_load((Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text())
    for name, job in config.items():
        if not isinstance(job, dict) or "stage" not in job or name == "sync_develop":
            continue
        for rule in job.get("rules") or []:
            condition = rule.get("if", "") if isinstance(rule, dict) else ""
            if "schedule" in condition and rule.get("when") != "never":
                assert any(
                    variable in condition
                    for variable in ("NIGHTLY_INTEG", "ZAP_DAST", "LOCAL_DEP_NIGHTLY")
                ), (name, condition)


# ── meeting events probe ──────────────────────────────────────────────────


class _FakeRuleBus:
    """A bus and queue whose rule starts delivering after ``ready_after`` puts."""

    def __init__(self, ready_after: int) -> None:
        self.ready_after = ready_after
        self.puts: list[dict] = []
        self.queue: list[dict] = []
        self.deleted: list[str] = []

    def put_events(self, Entries):  # noqa: N803 - boto3's name
        self.puts.extend(Entries)
        if len(self.puts) > self.ready_after:
            for entry in Entries:
                body = {"source": entry["Source"], "detail-type": entry["DetailType"]}
                self.queue.append(
                    {"Body": json.dumps(body), "ReceiptHandle": str(len(self.puts))}
                )
        return {"FailedEntryCount": 0}

    def receive_message(self, **_kwargs):
        messages, self.queue = self.queue, []
        return {"Messages": messages}

    def delete_message(self, QueueUrl, ReceiptHandle):  # noqa: N803 - boto3's names
        self.deleted.append(ReceiptHandle)


@pytest.fixture
def _probe_clock(monkeypatch):
    """The probe's clock: one second per call, and sleeps that advance it at once."""
    import meeting_events_probe  # noqa: PLC0415

    now = {"t": 0.0}

    def monotonic() -> float:
        now["t"] += 1.0
        return now["t"]

    def sleep(seconds: float) -> None:
        now["t"] += seconds

    monkeypatch.setattr(meeting_events_probe.time, "monotonic", monotonic)
    monkeypatch.setattr(meeting_events_probe.time, "sleep", sleep)
    return now


def test_the_events_probe_starts_the_meeting_only_once_its_rule_delivers(_probe_clock) -> None:
    import meeting_events_probe  # noqa: PLC0415

    bus = _FakeRuleBus(ready_after=2)
    meeting_events_probe.wait_for_rule(bus, bus, "b", "q", "m", timeout_s=30, min_age_s=0)
    # Two undelivered, then three delivered in a row.
    assert len(bus.puts) == 2 + meeting_events_probe.RULE_READY_IN_A_ROW
    assert {entry["Source"] for entry in bus.puts} == {meeting_events_probe.RULE_READY_SOURCE}
    assert all(json.loads(entry["Detail"]) == {"meetingId": "m"} for entry in bus.puts)
    # Its own events are taken off the queue, so none is read as one of LMA's.
    assert bus.deleted == ["3", "4", "5"] and not bus.queue


class _FlakyRuleBus(_FakeRuleBus):
    """A rule that delivers the puts whose 1-based numbers are in ``delivers``."""

    def __init__(self, delivers: set[int]) -> None:
        super().__init__(ready_after=0)
        self.delivers = delivers

    def put_events(self, Entries):  # noqa: N803 - boto3's name
        self.puts.extend(Entries)
        if len(self.puts) in self.delivers:
            body = {"source": Entries[0]["Source"], "detail-type": Entries[0]["DetailType"]}
            self.queue.append({"Body": json.dumps(body), "ReceiptHandle": str(len(self.puts))})
        return {"FailedEntryCount": 0}


def test_the_events_probe_waits_for_deliveries_in_a_row_not_the_first_one(_probe_clock) -> None:
    """One delivery then a miss is a rule still reaching EventBridge's hosts."""
    import meeting_events_probe  # noqa: PLC0415

    bus = _FlakyRuleBus(delivers={1, 3, 4, 5})
    meeting_events_probe.wait_for_rule(bus, bus, "b", "q", "m", timeout_s=30, in_a_row=3, min_age_s=0)
    assert len(bus.puts) == 5


def test_the_events_probe_waits_until_its_rule_is_a_minute_old_however_soon_it_delivers(_probe_clock) -> None:
    """A rule that delivers at once can still miss an event seconds later."""
    import meeting_events_probe  # noqa: PLC0415

    assert meeting_events_probe.RULE_MIN_AGE_SECONDS >= 60
    bus = _FakeRuleBus(ready_after=0)
    started = _probe_clock["t"]
    meeting_events_probe.wait_for_rule(bus, bus, "b", "q", "m", timeout_s=300)
    assert _probe_clock["t"] - started >= meeting_events_probe.RULE_MIN_AGE_SECONDS
    assert len(bus.puts) > meeting_events_probe.RULE_READY_IN_A_ROW
    # Paced once delivering, not a tight loop of puts for the whole minute.
    assert len(bus.puts) <= meeting_events_probe.RULE_MIN_AGE_SECONDS / meeting_events_probe.RULE_READY_PAUSE_SECONDS


def test_the_events_probe_starts_after_a_late_miss_only_with_a_fresh_run_of_deliveries(_probe_clock) -> None:
    """A miss near the end of the minute restarts the count of deliveries in a row."""
    import meeting_events_probe  # noqa: PLC0415

    in_a_row = meeting_events_probe.RULE_READY_IN_A_ROW
    clock = _probe_clock

    class _MissesLate(_FakeRuleBus):
        def put_events(self, Entries):  # noqa: N803 - boto3's name
            self.puts.extend(Entries)
            if not 55 <= clock["t"] < 60:
                body = {"source": Entries[0]["Source"], "detail-type": Entries[0]["DetailType"]}
                self.queue.append({"Body": json.dumps(body), "ReceiptHandle": str(len(self.puts))})
            return {"FailedEntryCount": 0}

    bus = _MissesLate(ready_after=0)
    meeting_events_probe.wait_for_rule(bus, bus, "b", "q", "m", timeout_s=300)
    delivered = [int(handle) for handle in bus.deleted]
    assert len(delivered) < len(bus.puts)  # the late window missed something
    # It started on a run of deliveries, with none missed since.
    last = len(bus.puts)
    assert delivered[-in_a_row:] == list(range(last - in_a_row + 1, last + 1))


def test_an_event_only_the_control_rule_received_counts_once() -> None:
    import meeting_events_probe  # noqa: PLC0415

    started = {"id": "e1", "detail-type": "Meeting Started", "detail": {"meetingId": "m"}}
    joining = {"id": "e2", "detail-type": "Virtual Participant Status Changed", "detail": {"vpStatus": "JOINING"}}
    ended = {"id": "e3", "detail-type": "Meeting Ended", "detail": {"meetingId": "m"}}
    merged = meeting_events_probe.with_control_events([started, ended], [ended, joining, started])
    assert merged == [started, ended, joining]
    assert meeting_events_probe.with_control_events([started], []) == [started]


def test_the_events_probe_fails_when_its_rule_never_delivers(monkeypatch) -> None:
    import meeting_events_probe  # noqa: PLC0415

    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(meeting_events_probe.time, "monotonic", lambda: next(clock))
    bus = _FakeRuleBus(ready_after=10**6)
    with pytest.raises(RuntimeError, match="did not deliver 3 events in a row"):
        meeting_events_probe.wait_for_rule(bus, bus, "b", "q", "m", timeout_s=60)


def test_the_events_probe_rule_admits_its_own_event_beside_lmas() -> None:
    """Its own event is matched by the rule, under a source no LMA subscriber reads."""
    import meeting_events_probe  # noqa: PLC0415

    source = (Path(__file__).resolve().parent / "meeting_events_probe.py").read_text()
    assert '"source": ["lma", RULE_READY_SOURCE]' in source
    assert meeting_events_probe.RULE_READY_SOURCE != "lma"


# ── live guidance probe ───────────────────────────────────────────────────


def _guidance_summary(changed: bool, sources: list[str]) -> dict:
    status_source = "assistant" if changed else "user"
    return {
        "run_count": 1,
        "checklist": [{"ItemId": "a", "StatusSource": status_source}],
        "guidance": [{"Source": source} for source in sources],
    }


def test_the_guidance_probe_keeps_waiting_after_a_run_that_only_updates_the_checklist() -> None:
    live_guidance_probe = pytest.importorskip("live_guidance_probe")

    assert not live_guidance_probe.runs_are_observed(_guidance_summary(True, []))
    # A guidance-category item from another source is not what a run publishes.
    assert not live_guidance_probe.runs_are_observed(_guidance_summary(True, ["other"]))
    assert not live_guidance_probe.runs_are_observed(_guidance_summary(False, ["live-guidance"]))
    assert live_guidance_probe.runs_are_observed(_guidance_summary(True, ["live-guidance"]))


def test_a_nightly_test_that_stalls_has_its_stack_printed_before_the_job_times_out() -> None:
    """faulthandler_timeout on the nightly's pytest run, well inside the shard's job timeout."""
    import yaml  # noqa: PLC0415

    root = Path(__file__).resolve().parents[1]
    makefile = (root / "Makefile").read_text()
    recipe = makefile.split("\ninteg-tests-nightly:", 1)[1].split("\n\n", 1)[0]
    found = re.search(r"-o faulthandler_timeout=(\d+)", recipe)
    assert found, recipe
    seconds = int(found.group(1))
    job = yaml.safe_load((root / ".gitlab-ci.yml").read_text())["nightly_integ_tests"]
    job_minutes = int(re.fullmatch(r"(\d+)m", job["timeout"]).group(1))
    # Longer than the slowest test (about 4.5 minutes), and short enough that a
    # test started in the shard's first half still gets its stack printed.
    assert 300 <= seconds <= job_minutes * 60 / 2


def test_the_nightly_tests_install_the_headless_shell_their_browser_checks_launch() -> None:
    """launch(headless=True) runs Playwright's headless shell, which --no-shell leaves out."""
    import yaml  # noqa: PLC0415

    config = yaml.safe_load((Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text())
    steps = [str(step) for step in config["nightly_integ_tests"]["before_script"]]
    installs = [step for step in steps if "playwright install" in step]
    assert installs, steps
    assert all("--no-shell" not in step for step in installs), installs


def test_the_triage_agent_is_told_how_to_reach_lmas_logs() -> None:
    """Its first log read must be in the allowed form and look where LMA logs."""
    import failure_agent  # noqa: PLC0415

    assert "Do not set AWS_PROFILE" in failure_agent._AGENT_TASK
    assert "--log-group-name-prefix /<stack>-" in failure_agent._AGENT_TASK
    assert "Bash(aws lambda list-functions*)" in failure_agent._ALLOWED_TOOLS
    # Read-only verbs only.
    for rule in failure_agent._ALLOWED_TOOLS:
        if rule.startswith("Bash(aws "):
            verb = rule.split()[2]
            assert verb.startswith(("describe-", "list-", "get-", "filter-", "start-query", "query", "scan")), rule


def _events_observed(control):
    return {
        "timeline": {"rule_ready": "t1"},
        "received": [{"detailType": "Virtual Participant Status Changed"}],
        "control_events": control,
        "control_rule_age_s": 86400.0,
    }


def test_a_missing_event_the_control_rule_saw_is_put_on_the_runs_new_rule() -> None:
    import meeting_events_probe  # noqa: PLC0415

    text = meeting_events_probe.diagnosis(
        _events_observed([{"detailType": "Meeting Started", "meetingId": "m"}]), "Meeting Started"
    )
    assert "only the run's new rule missed it" in text and "86400 s old" in text
    assert '"rule_ready": "t1"' in text


def test_events_only_the_control_rule_received_are_counted_not_reported_as_unpublished() -> None:
    """Its events count as received, so a failure on them is about how many."""
    import meeting_events_probe  # noqa: PLC0415

    vp = "Virtual Participant Status Changed"
    twice = [
        {"detailType": vp, "id": "e1", "vpStatus": "JOINING"},
        {"detailType": vp, "id": "e2", "vpStatus": "JOINING"},
    ]
    observed = {**_events_observed(twice), "received": []}
    text = meeting_events_probe.diagnosis(observed, vp, "JOINING")
    assert "saw 2 Virtual Participant Status Changed JOINING, the run's rule 0" in text
    assert "about how many" in text and "not published" not in text


def test_a_missing_event_the_control_rule_did_not_see_is_put_on_publishing() -> None:
    import meeting_events_probe  # noqa: PLC0415

    text = meeting_events_probe.diagnosis(_events_observed([]), "Meeting Started")
    assert "not published for this meeting" in text
    assert "control rule: not read" in meeting_events_probe.diagnosis(
        _events_observed(None), "Meeting Started"
    )


class _ControlQueue:
    def __init__(self, bodies):
        self.batches = [
            [{"Body": json.dumps(b), "ReceiptHandle": str(i)} for i, b in enumerate(bodies)]
        ]
        self.deleted, self.released = [], []
        self.in_flight = 0  # held by another reader

    def get_queue_attributes(self, QueueUrl, AttributeNames):  # noqa: N803
        held = self.in_flight + len(self.released_pending())
        return {"Attributes": {"ApproximateNumberOfMessagesNotVisible": str(held)}}

    def released_pending(self):
        return [m for batch in self.received for m in batch if m["ReceiptHandle"] not in self.deleted]

    def receive_message(self, **_kwargs):
        batch = self.batches.pop(0) if self.batches else []
        self.received = [*getattr(self, "received", []), batch]
        return {"Messages": batch}

    def delete_message(self, QueueUrl, ReceiptHandle):  # noqa: N803 - boto3's names
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout):  # noqa: N803
        self.released.append(ReceiptHandle)


def test_the_control_queue_read_takes_this_meetings_events_and_releases_others() -> None:
    import meeting_events_probe  # noqa: PLC0415

    mine = {"detail-type": "Meeting Started", "id": "e1", "time": "t", "detail": {"meetingId": "m", "owner": "x"}}
    other = {"detail-type": "Meeting Started", "id": "e2", "time": "t", "detail": {"meetingId": "n"}}
    queue = _ControlQueue([mine, other])
    found, drained = meeting_events_probe.read_control(queue, "q", "m")
    assert found == [mine]
    assert drained and queue.deleted == ["0"] and queue.released == ["1"]


def test_a_control_queue_read_that_stops_at_its_limit_says_so() -> None:
    import meeting_events_probe  # noqa: PLC0415

    other = {"detail-type": "Meeting Started", "id": "e2", "time": "t", "detail": {"meetingId": "n"}}
    queue = _ControlQueue([other])
    queue.batches = [list(queue.batches[0]) for _ in range(3)]
    found, drained = meeting_events_probe.read_control(queue, "q", "m", passes=3)
    assert found == [] and not drained
    observed = {**_events_observed([]), "control_drained": False}
    assert "not read to the end" in meeting_events_probe.diagnosis(observed, "Meeting Started")


def test_a_control_rule_too_new_to_tell_does_not_blame_publishing() -> None:
    import meeting_events_probe  # noqa: PLC0415

    for age in (0.0, None):
        observed = {**_events_observed([]), "control_rule_age_s": age}
        text = meeting_events_probe.diagnosis(observed, "Meeting Started")
        assert "too new to tell" in text and "not published" not in text


def test_the_control_rule_is_used_only_where_it_is_asked_for(monkeypatch) -> None:
    """A probe run by hand leaves nothing standing on someone's bus."""
    import meeting_events_probe  # noqa: PLC0415
    import yaml  # noqa: PLC0415

    monkeypatch.delenv(meeting_events_probe.CONTROL_ENV_VAR, raising=False)
    assert not meeting_events_probe.control_enabled()
    monkeypatch.setenv(meeting_events_probe.CONTROL_ENV_VAR, "1")
    assert meeting_events_probe.control_enabled()
    config = yaml.safe_load((Path(__file__).resolve().parents[1] / ".gitlab-ci.yml").read_text())
    assert config["nightly_integ_tests"]["variables"][meeting_events_probe.CONTROL_ENV_VAR] == "1"


def test_the_control_rule_takes_only_probe_meetings_from_lma() -> None:
    import meeting_events_probe  # noqa: PLC0415

    pattern = meeting_events_probe.CONTROL_PATTERN
    assert pattern["source"] == ["lma"]
    assert pattern["detail"]["meetingId"] == [{"prefix": "integ-test-events-"}]


class _NotFound(Exception):
    pass


class _FakeControlAws:
    """Enough of EventBridge and SQS for ensure_control and remove_control."""

    class exceptions:  # noqa: N801 - boto3's attribute name
        ResourceNotFoundException = _NotFound
        QueueDoesNotExist = _NotFound

    def __init__(self, rule=None, targets=(), policy=None, fail=None):
        self.rule = rule
        self.targets = list(targets)
        self.policy = policy
        self.fail = fail
        self.calls: list[str] = []

    # SQS
    def create_queue(self, QueueName, Attributes):  # noqa: N803
        return {"QueueUrl": "https://q/control"}

    def get_queue_attributes(self, QueueUrl, AttributeNames):  # noqa: N803
        attributes = {"QueueArn": "arn:q"}
        if self.policy is not None:
            attributes["Policy"] = json.dumps(self.policy)
        return {"Attributes": attributes}

    def set_queue_attributes(self, QueueUrl, Attributes):  # noqa: N803
        self.calls.append("set_policy")
        self.policy = json.loads(Attributes["Policy"])

    def get_queue_url(self, QueueName):  # noqa: N803
        return {"QueueUrl": "https://q/control"}

    def delete_queue(self, QueueUrl):  # noqa: N803
        self.calls.append("delete_queue")

    # EventBridge
    def describe_rule(self, Name, EventBusName):  # noqa: N803
        if self.rule is None:
            raise _NotFound()
        return self.rule

    def put_rule(self, **kwargs):
        self.calls.append("put_rule")
        self.rule = {
            "Arn": "arn:rule",
            "Description": kwargs["Description"],
            "State": kwargs["State"],
            "EventPattern": kwargs["EventPattern"],
        }
        return {"RuleArn": "arn:rule"}

    def list_targets_by_rule(self, Rule, EventBusName):  # noqa: N803
        return {"Targets": self.targets}

    def put_targets(self, Rule, EventBusName, Targets):  # noqa: N803
        self.calls.append("put_targets")
        self.targets = Targets

    def remove_targets(self, **_kwargs):
        if self.fail == "remove_targets":
            raise PermissionError("AccessDenied")
        raise _NotFound()

    def delete_rule(self, **_kwargs):
        self.calls.append("delete_rule")


def _whole_control(age_days: int = 1) -> dict:
    import meeting_events_probe  # noqa: PLC0415

    created = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat(timespec="seconds")
    return {
        "rule": {
            "Arn": "arn:rule",
            "Description": f"created {created}; standing control",
            "State": "ENABLED",
            "EventPattern": json.dumps(meeting_events_probe.CONTROL_PATTERN),
        },
        "targets": [{"Id": "queue", "Arn": "arn:q"}],
        "policy": meeting_events_probe._queue_policy("arn:q", "arn:rule"),
    }


def test_a_missing_control_rule_is_made_whole_and_reported_new() -> None:
    import meeting_events_probe  # noqa: PLC0415

    aws = _FakeControlAws()
    _url, age = meeting_events_probe.ensure_control(aws, aws, "bus")
    assert age == 0.0 and aws.calls == ["put_rule", "set_policy", "put_targets"]


def test_a_whole_control_rule_is_left_alone_and_its_age_read() -> None:
    import meeting_events_probe  # noqa: PLC0415

    aws = _FakeControlAws(**_whole_control(age_days=1))
    _url, age = meeting_events_probe.ensure_control(aws, aws, "bus")
    assert aws.calls == [] and 86000 < age < 86500


def test_a_control_rule_left_without_its_target_or_policy_is_repaired_and_counts_as_new() -> None:
    """A rule that delivers nothing must not be read as 'not published'."""
    import meeting_events_probe  # noqa: PLC0415

    for broken in ({"targets": []}, {"policy": None}):
        aws = _FakeControlAws(**{**_whole_control(), **broken})
        _url, age = meeting_events_probe.ensure_control(aws, aws, "bus")
        assert age == 0.0
        assert aws.targets and aws.policy == meeting_events_probe._queue_policy("arn:q", "arn:rule")
        # Restamped, so the next run reads the repaired path's age, not the rule's first.
        _url, again = meeting_events_probe.ensure_control(aws, aws, "bus")
        assert again < meeting_events_probe.CONTROL_MIN_AGE_SECONDS


def test_removing_the_control_rule_reports_a_step_that_failed(monkeypatch) -> None:
    import meeting_events_probe  # noqa: PLC0415

    for fail, expected in ((None, []), ("remove_targets", ["remove the rule's target"])):
        aws = _FakeControlAws(fail=fail)
        monkeypatch.setattr(meeting_events_probe.boto3, "Session", lambda **_k: type("S", (), {"client": lambda self, _n: aws})())
        monkeypatch.setattr(meeting_events_probe, "bus_name", lambda *_a, **_k: "bus")
        failures = meeting_events_probe.remove_control("stack")
        assert [f.split(":")[0] for f in failures] == expected
        assert aws.calls == ["delete_rule", "delete_queue"]


def test_a_control_rule_that_could_not_be_read_says_why() -> None:
    import meeting_events_probe  # noqa: PLC0415

    observed = {**_events_observed(None), "timeline": {"control_error": "AccessDeniedException"}}
    text = meeting_events_probe.diagnosis(observed, "Meeting Started")
    assert "not read (AccessDeniedException)" in text and "set LMA_INTEG_EVENTS_CONTROL" not in text


def test_a_control_read_with_another_runs_messages_in_flight_is_not_drained() -> None:
    import meeting_events_probe  # noqa: PLC0415

    queue = _ControlQueue([])
    queue.batches = []
    queue.in_flight = 2
    found, drained = meeting_events_probe.read_control(queue, "q", "m")
    assert found == [] and not drained


def test_a_disabled_or_outdated_control_rule_is_put_back_and_counts_as_new() -> None:
    import meeting_events_probe  # noqa: PLC0415

    for change in ({"State": "DISABLED"}, {"EventPattern": json.dumps({"source": ["lma"]})}):
        whole = _whole_control()
        aws = _FakeControlAws(**{**whole, "rule": {**whole["rule"], **change}})
        _url, age = meeting_events_probe.ensure_control(aws, aws, "bus")
        assert age == 0.0 and aws.calls == ["put_rule"]
        aws.rule = {**aws.rule, "State": "ENABLED", "EventPattern": json.dumps(meeting_events_probe.CONTROL_PATTERN)}
        _url, again = meeting_events_probe.ensure_control(aws, aws, "bus")
        assert again < meeting_events_probe.CONTROL_MIN_AGE_SECONDS


def _counted(received, control):
    return {**_events_observed(control), "received": received}


def test_too_many_events_is_not_read_as_a_missed_one() -> None:
    import meeting_events_probe  # noqa: PLC0415

    two = [{"detailType": "Meeting Started", "id": "a"}, {"detailType": "Meeting Started", "id": "b"}]
    text = meeting_events_probe.diagnosis(_counted(two, two), "Meeting Started")
    assert "saw 2 Meeting Started, the run's rule 2 — not a missed event" in text
    assert "missed it" not in text and "not published" not in text


def test_a_missing_vp_status_is_judged_on_that_status_alone() -> None:
    import meeting_events_probe  # noqa: PLC0415

    vp = "Virtual Participant Status Changed"
    run = [{"detailType": vp, "id": "1", "vpStatus": "INITIALIZING"}]
    control = [*run, {"detailType": vp, "id": "2", "vpStatus": "JOINING"}]
    missing = meeting_events_probe.diagnosis(_counted(run, control), vp, "MANUAL_ACTION_REQUIRED")
    assert "did not see Virtual Participant Status Changed MANUAL_ACTION_REQUIRED either" in missing
    carried = meeting_events_probe.diagnosis(_counted(run, control), vp, "JOINING")
    assert "saw 1 Virtual Participant Status Changed JOINING, the run's rule 0" in carried
    assert "the bus carried it and only the run's new rule missed it" in carried


def test_removing_the_control_rule_from_a_stack_without_a_bus_is_reported(monkeypatch) -> None:
    import meeting_events_probe  # noqa: PLC0415

    monkeypatch.setattr(meeting_events_probe, "bus_name", lambda *_a, **_k: None)
    monkeypatch.setattr(meeting_events_probe.boto3, "Session", lambda **_k: type("S", (), {"client": lambda self, _n: None})())
    assert meeting_events_probe.remove_control("stack") == [
        "find the stack's meeting event bus: it has no MeetingEventBusName output"
    ]


def test_the_served_embed_origins_check_holds_the_empty_default_too(monkeypatch) -> None:
    """The origins reach the UI through runtime-config.json, which carries the
    parameter whatever its value, so the check compares the empty default too
    rather than skipping it."""
    import test_embed_origins  # noqa: PLC0415

    monkeypatch.setattr(
        test_embed_origins, "_get", lambda _url: json.dumps({"VITE_ALLOWED_EMBED_ORIGINS": ""})
    )
    test_embed_origins.test_served_runtime_config_carries_the_embed_origins(
        {"CloudfrontEndpoint": "https://d.example.net/"}, ""
    )
    monkeypatch.setattr(test_embed_origins, "_get", lambda _url: "<html>index</html>")
    with pytest.raises(pytest.fail.Exception, match="no runtime-config.json"):
        test_embed_origins.test_served_runtime_config_carries_the_embed_origins(
            {"CloudfrontEndpoint": "https://d.example.net/"}, ""
        )


def test_the_mcp_layer_contents_check_skips_as_an_optional_feature_with_no_mcp_server() -> None:
    """With no layer attached and the AI stack's record ``none``, no MCP server is
    installed; the skip must carry optional_feature so --no-skips leaves it a skip."""
    import test_meeting_assist_layers as layers  # noqa: PLC0415

    added: list = []
    request = mock.Mock()
    request.node.add_marker.side_effect = added.append
    for recorded in ("none", None):
        added.clear()
        with (
            mock.patch.object(layers, "_layers", return_value=[]),
            mock.patch.object(layers, "_recorded_mcp_layer", return_value=recorded),
            pytest.raises(pytest.skip.Exception, match="no MCP server is installed"),
        ):
            layers.test_mcp_layer_leaves_out_the_meeting_assistant_s_pinned_packages("s", None, request)
        assert [m.name for m in added] == ["optional_feature"], recorded


def test_the_mcp_layer_contents_check_fails_when_a_recorded_layer_is_not_attached() -> None:
    import test_meeting_assist_layers as layers  # noqa: PLC0415

    request = mock.Mock()
    arn = "arn:aws:lambda:us-east-1:123456789012:layer:s-mcp-servers:3"
    with (
        mock.patch.object(layers, "_layers", return_value=[]),
        mock.patch.object(layers, "_recorded_mcp_layer", return_value=arn),
        pytest.raises(pytest.fail.Exception, match="no MCP servers layer is attached"),
    ):
        layers.test_mcp_layer_leaves_out_the_meeting_assistant_s_pinned_packages("s", None, request)
    request.node.add_marker.assert_not_called()


class _FakeProfileStore:
    """A store with profiles, as on a deployment that runs its read-only default profile."""

    def __init__(self) -> None:
        import meeting_consent_probe

        self.errors = meeting_consent_probe._lma_config()
        self.active: str | None = None
        self.profiles: dict[str, dict] = {"default": {}}

    def active_profile_name(self, consistent_read: bool = False):
        return self.active

    def read_profile(self, name: str, consistent_read: bool = False):
        from types import SimpleNamespace

        body = self.profiles.get(name)
        return SimpleNamespace(
            exists=body is not None,
            body=json.loads(json.dumps(body or {})),
            version=1,
            metadata={"Managed": name == "default"},
        )

    def create_profile(self, name, *, updated_by, copy_from, description=""):
        self.profiles[name] = json.loads(json.dumps(self.profiles[copy_from]))

    def activate_profile(self, name, *, updated_by):
        self.active = None if name == "default" else name

    def delete_profile(self, name, *, updated_by):
        if name not in self.profiles:
            raise self.errors.ProfileNotFound(f"there is no configuration profile named {name!r}")
        del self.profiles[name]

    def write_section(self, name, section, values, *, updated_by, expected_version, comment=None):
        self.profiles[name][section] = dict(values)
        return 2

    def write_profile(self, name, body, *, updated_by, expected_version, comment=None):
        self.profiles[name] = dict(body)
        return 2


def test_two_sections_changed_on_a_default_deployment_share_one_temporary_profile() -> None:
    """test_recording_deletion.py changes Retention and Recording in one run."""
    import meeting_consent_probe

    store = _FakeProfileStore()
    retention = meeting_consent_probe.ConsentSettingsOverride(store=store, section="retention")
    recording = meeting_consent_probe.ConsentSettingsOverride(store=store, section="recording")
    retention.save()
    recording.save_on(retention.profile)
    assert store.active == retention.TEMPORARY_PROFILE == recording.profile
    retention.apply(recordingDeletionAfterSummary="immediately")
    recording.apply(recordAudio=True)
    recording.restore()
    retention.restore()
    assert store.active is None
    assert set(store.profiles) == {"default"}


def test_the_recording_deletion_settings_change_their_second_section_on_the_first_ones_profile() -> None:
    import inspect

    import test_recording_deletion

    source = inspect.getsource(test_recording_deletion.settings)
    assert "recording.save_on(retention.profile)" in source
    assert "recording.save()" not in source


def _first_attendee_wait_seconds() -> float:
    """FIRST_ATTENDEE_WAIT_MS of the Virtual Participant, read from its source."""
    import re

    source = (
        Path(__file__).resolve().parents[1]
        / "lma-virtual-participant-stack" / "backend" / "src" / "first-attendee-wait.ts"
    ).read_text()
    match = re.search(r"FIRST_ATTENDEE_WAIT_MS\s*=\s*(\d+)\s*\*\s*60_000", source)
    assert match, "FIRST_ATTENDEE_WAIT_MS is no longer written as <minutes> * 60_000"
    return int(match.group(1)) * 60.0


def test_the_alone_exit_wait_outlasts_the_vps_wait_for_a_first_attendee() -> None:
    """Nobody joins the live test meeting, so the VP leaves only after that wait."""
    import test_vp_live_meeting

    wait = _first_attendee_wait_seconds()
    assert test_vp_live_meeting.FIRST_ATTENDEE_WAIT_S == wait
    assert test_vp_live_meeting.ALONE_EXIT_TIMEOUT_S >= wait + 120


def test_a_scheduled_vp_gets_as_long_to_write_its_meeting_as_a_launched_one_to_join() -> None:
    import test_meeting_preparation
    import test_vp_live_meeting

    assert (
        test_meeting_preparation.SCHEDULED_JOIN_TO_RECORD_TIMEOUT_S
        >= test_vp_live_meeting.JOIN_TIMEOUT_S
    )


def test_live_meeting_ui_probe_reports_the_answer_frames_it_received() -> None:
    """The live meeting UI probe's diagnosis of an answer that did not arrive
    whole: the frames of the page's chat token subscription after the question,
    by type, and the other frames, sockets opened and closed meanwhile."""
    from live_meeting_ui_probe import answer_frames  # pylint: disable=import-outside-toplevel
    from ui_browser import Socket  # pylint: disable=import-outside-toplevel

    socket = Socket("wss://ws.example.com/prod")
    socket.sent = [
        json.dumps({"action": "subscribe", "id": "s1", "field": "onUpdateCall", "args": {}}),
        json.dumps({"action": "subscribe", "id": "s7", "field": "onAddChatToken", "args": {}}),
    ]
    socket.frames = [
        (99.0, "data", "s1"),
        (100.5, "ack", "s7"),
        (101.0, "data", "s7"),
        (102.5, "data", "s7"),
        (103.0, "data", "s1"),
        (104.0, "pong", None),
    ]
    socket.closed, socket.closed_at = True, 110.0
    assert answer_frames([socket], asked_at=100.0) == {
        "chat_frames": {"ack": 1, "data": 2},
        "last_chat_frame_s": 2.5,
        "other_frames": {"data": 1, "pong": 1},
        "sockets_opened": 0,
        "sockets_closed": 1,
    }


def test_the_ws_stream_probe_reads_the_engine_the_meeting_record_names() -> None:
    import ws_stream_probe

    assert ws_stream_probe.transcription_engine(None) is None
    assert ws_stream_probe.transcription_engine({"PK": {"S": "c#m"}}) is None
    assert (
        ws_stream_probe.transcription_engine({"TranscriptionEngine": {"S": "TRANSCRIBE"}})
        == "TRANSCRIBE"
    )
    assert (
        ws_stream_probe.transcription_engine({"TranscriptionEngine": {"S": "MICROVM_ASR"}})
        == "MICROVM_ASR"
    )


def test_the_ws_stream_probe_records_the_engine_with_the_meeting() -> None:
    import itertools

    import ws_stream_probe

    ddb = mock.Mock()
    ddb.get_item.return_value = {
        "Item": {"PK": {"S": "c#m"}, "TranscriptionEngine": {"S": "TRANSCRIBE"}}
    }
    ddb.query.return_value = {"Count": 0}
    cfn = mock.Mock()
    session = mock.Mock(region_name="us-east-2")
    session.client.side_effect = lambda name: {"cloudformation": cfn, "dynamodb": ddb}[name]
    with (
        mock.patch.object(ws_stream_probe.boto3, "Session", return_value=session),
        mock.patch.object(
            ws_stream_probe,
            "_outputs",
            return_value={
                "LMAWebsocketEndpoint": "wss://example/api/v1/ws",
                "CognitoUserPoolClientId": "client",
                "MCPServerUserPoolId": "pool",
            },
        ),
        mock.patch.object(ws_stream_probe.cognito_test_user, "resolve", return_value=("u", "p")),
        mock.patch.object(ws_stream_probe, "_mint_tokens", return_value={}),
        mock.patch.object(ws_stream_probe.meeting_cleanup, "track"),
        mock.patch.object(ws_stream_probe, "_stream_wav", new=mock.AsyncMock(return_value="OPEN")),
        mock.patch.object(ws_stream_probe, "_event_sourcing_table", return_value="table"),
        mock.patch.object(ws_stream_probe.time, "sleep"),
        # Each reading 40 s after the last: the deadline is taken at 0 s, one poll
        # runs at 40 s, and the reading at 80 s ends the 60 s wait.
        mock.patch.object(
            ws_stream_probe.time, "monotonic", side_effect=(40.0 * n for n in itertools.count())
        ),
    ):
        result = ws_stream_probe.run_probe("stack", region="us-east-2", call_id="m")

    assert result["meeting_created"] is True
    assert result["segment_count"] == 0
    assert result["transcription_engine"] == "TRANSCRIBE"
    assert ddb.get_item.call_count == 1


@pytest.mark.parametrize(
    ("engine", "named", "pointed_at"),
    [
        ("TRANSCRIBE", "Amazon Transcribe", "[TRANSCRIBING]"),
        ("MICROVM_ASR", "the ASR MicroVM engine", "/aws/lambda-microvms/"),
    ],
)
def test_a_meeting_without_segments_is_reported_with_the_engine_its_record_names(
    engine: str, named: str, pointed_at: str
) -> None:
    import ws_stream_probe

    message = ws_stream_probe.no_segments_message(
        {"call_id": "ws-probe-1", "transcription_engine": engine}
    )
    assert "ws-probe-1" in message
    assert f"names {named} as the engine" in message
    assert pointed_at in message
    assert "processTranscriptionResults" in message
    # The message states the recorded engine, never a default it assumes.
    assert "by default" not in message


def test_a_meeting_whose_record_names_no_engine_is_reported_as_such() -> None:
    import ws_stream_probe

    message = ws_stream_probe.no_segments_message(
        {"call_id": "ws-probe-2", "transcription_engine": None}
    )
    assert "names no transcription engine" in message
    assert "[ASR]" in message and "[TRANSCRIBING]" in message
