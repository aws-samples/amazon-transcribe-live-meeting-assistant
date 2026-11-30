# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Shared fixtures for LMA integration tests.

Unlike the unit tests in ``lib/lma_sdk/tests`` (which mock boto3), these run
against a REAL deployed LMA stack using the caller's AWS credentials. They are
read-mostly and safe to repeat; the one mutating test (VP lifecycle) cleans up
after itself.

Target stack resolution (in priority order):
  1. ``--stack-name`` pytest CLI option
  2. ``LMA_STACK_NAME`` environment variable
  3. defaults to ``LMA``

Region resolution: ``LMA_REGION`` / ``AWS_DEFAULT_REGION`` / ``AWS_REGION``,
else the session default. Uses ``AWS_PROFILE`` like every other repo command.
"""

from __future__ import annotations

import os

import pytest

from lma_sdk import LMAClient


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--stack-name",
        action="store",
        default=None,
        help="LMA CloudFormation stack name (else $LMA_STACK_NAME, else 'LMA').",
    )
    parser.addoption(
        "--vp-platform",
        action="store",
        default="ZOOM",
        help="Platform for the VP lifecycle test (ZOOM|TEAMS|CHIME|WEBEX|GOOGLE_MEET).",
    )
    parser.addoption(
        "--vp-meeting-id",
        action="store",
        default=os.environ.get("LMA_TEST_MEETING_ID", ""),
        help="Real meeting ID for the opt-in live VP join test (else skipped).",
    )
    parser.addoption(
        "--vp-meeting-password",
        action="store",
        default=os.environ.get("LMA_TEST_MEETING_PASSWORD", ""),
        help="Meeting password for the opt-in live VP join test.",
    )
    parser.addoption(
        "--no-skips",
        action="store_true",
        default=os.environ.get("LMA_INTEG_NO_SKIP", "") not in ("", "0", "false"),
        help=(
            "Treat a skipped test as a failure. For the scheduled pipeline, where "
            "the opt-in tests are the point of the run and a silent skip would "
            "report green having checked nothing."
        ),
    )
    parser.addoption(
        "--shard",
        action="store",
        default=None,
        metavar="K/N",
        help=(
            "Run only shard K of N: whole test files, balanced by the running "
            "times in shard_weights.json (see shard.py). For the scheduled "
            "pipeline, which runs the suite as N jobs."
        ),
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Under ``--shard K/N``, deselect the tests of every other shard.

    ``trylast`` so ``-m`` has already deselected what it will: every shard then
    balances the same set of files and computes the same assignment.
    """
    value = config.getoption("--shard")
    if not value:
        return
    import shard  # pylint: disable=import-outside-toplevel

    try:
        index, total = shard.parse_shard(value)
    except ValueError as err:
        raise pytest.UsageError(str(err)) from err
    placed = shard.assign(sorted({item.path.name for item in items}), total, shard.load_weights())
    keep = [item for item in items if placed[item.path.name] == index]
    dropped = [item for item in items if placed[item.path.name] != index]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = keep


@pytest.hookimpl(hookwrapper=True)
# `call` is unused but its name and position are fixed by pytest's hookspec.
def pytest_runtest_makereport(  # pylint: disable=unused-argument
    item: pytest.Item, call: pytest.CallInfo[None]
):
    """Under ``--no-skips``, rewrite a skipped outcome into a failure.

    The opt-in tests skip themselves when their credentials or optional
    dependencies are absent, which is right for a local run and wrong for the
    scheduled pipeline: a missing secret or a dropped requirement would produce a
    green run that exercised none of the audio path. Rewriting the outcome here
    rather than in each test means a skip added later is covered too.

    ``pytest.importorskip`` and ``@pytest.mark.skipif`` raise at different points,
    so both the call and setup phases are handled.
    """
    outcome = yield
    report = outcome.get_result()
    if item.config.getoption("--no-skips") and report.skipped and not _is_deselected_by_marker(item):
        reason = getattr(report, "longrepr", None)
        report.outcome = "failed"
        report.longrepr = (
            f"skipped under --no-skips, which this run forbids: {reason}"
        )
        item.user_properties.append((FAILURE_KIND_PROPERTY, "environment"))
    elif report.failed and item.get_closest_marker("external_meeting") is not None:
        item.user_properties.append((FAILURE_KIND_PROPERTY, "external"))


#: The JUnit property naming what kind of failure a failed case is (on the item:
#: pytest writes a case's properties from its teardown report), read by
#: junit_summary.py to group the night's failures: ``environment`` (the run
#: lacked something the test needs: a variable, a secret, a dependency) or
#: ``external`` (a test that joins a third-party meeting). Unset is LMA's own.
FAILURE_KIND_PROPERTY = "lma_failure_kind"


def _is_deselected_by_marker(item: pytest.Item) -> bool:
    """Whether a skip is a deliberate exclusion rather than an environment gap.

    ``--no-skips`` exists to catch gaps — a lapsed secret, a dropped dependency
    — by refusing to report green on a run that exercised nothing. Two kinds of
    skip are not gaps and must stay skips:

    ``live``
        Needs a real meeting. ``make integ-tests`` passes ``-m "not live"``,
        which *deselects* rather than skips and so never reaches here, but an
        explicit marker still might if the suite is invoked another way.

    ``optional_feature``
        Needs a stack feature that is off by default. The resources do not
        exist unless somebody opted in, so the test has nothing to assert
        against and its skip says so. Without this, adding a test for an
        off-by-default feature turns every nightly run red until the feature
        is enabled on the nightly stack — which is a decision about that
        stack's cost and deploy time, not something a new test should force.

    ``external_meeting``
        Joins a real meeting. It skips when no meeting is configured
        (``LMA_TEST_MEET_URL`` for the scripted-guest test,
        ``LMA_TEST_VP_LIVE_MEETING`` for the guest-free one), and when Google
        Meet turns the scripted guest away after its retries, which is the
        platform's decision and not an LMA failure. Once configured, the
        guest-free test does not skip: a missing secret fails it.
    """
    return any(
        item.get_closest_marker(name) is not None
        for name in ("live", "optional_feature", "external_meeting")
    )


@pytest.fixture(scope="session")
def stack_name(request: pytest.FixtureRequest) -> str:
    return (
        request.config.getoption("--stack-name")
        or os.environ.get("LMA_STACK_NAME")
        or "LMA"
    )


@pytest.fixture(scope="session")
def region() -> str | None:
    return (
        os.environ.get("LMA_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or os.environ.get("AWS_REGION")
    )


@pytest.fixture(scope="session")
def client(stack_name: str, region: str | None) -> LMAClient:
    """A real LMAClient bound to the target stack (session-scoped, cached)."""
    return LMAClient(stack_name=stack_name, region=region)


@pytest.fixture(scope="session")
def outputs(client: LMAClient) -> dict[str, str]:
    """CloudFormation stack outputs as a flat name->value dict.

    Fails the whole session fast if the stack doesn't exist, so every other
    test gets a clear reason rather than a cascade of confusing errors.
    """
    try:
        raw = client.stack.outputs()
    except Exception as err:  # noqa: BLE001
        pytest.fail(
            f"Could not read outputs for stack {client.stack_name!r} in "
            f"region {client.region!r}: {err}. Is the stack deployed and are "
            f"your AWS creds (AWS_PROFILE) correct?"
        )
    return {k: o.value for k, o in raw.items()}


@pytest.fixture(scope="session", autouse=True)
def meeting_list_integrity(stack_name: str, region: str | None):
    """Fail the run if a meeting it made left a row in the meetings list without its record.

    The CallIds are those the run gave meeting_cleanup (every test deletes its
    meetings through it, and some track them when they create them). At the end
    of the session their list rows are read from the list index; any whose meeting
    record is missing is removed and reported, as is any delete that did not
    complete. A run that tracked nothing reads nothing, so the plumbing tests,
    which have no stack, are unaffected. ``LMA_INTEG_LIST_CHECK=0`` turns it off.
    """
    import meeting_cleanup  # pylint: disable=import-outside-toplevel

    yield
    if not meeting_cleanup.enabled() or not (meeting_cleanup.tracked() or meeting_cleanup.failures()):
        return
    problems = meeting_cleanup.check_run(stack_name, region)
    if problems:
        pytest.fail(
            "the run left the meetings list inconsistent for meetings it made:\n  "
            + "\n  ".join(problems),
            pytrace=False,
        )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:  # pylint: disable=unused-argument
    """Write the access-check report when the session's tests recorded any check.

    test_role_access.py and test_security_access.py record every call they make
    in security_report.REPORT; the report goes to scratch/api-test-results/
    (ignored by git), or to $LMA_SECURITY_REPORT_DIR. A run that recorded
    nothing writes nothing, so other suites leave an earlier report in place.
    """
    import security_report  # pylint: disable=import-outside-toplevel

    written = security_report.write(security_report.REPORT)
    if written:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        totals = security_report.REPORT.totals()
        message = (
            f"access checks: {totals['pass']} passed, {totals['fail']} failed, "
            f"{totals['not-run']} not run; report: {written[1]}"
        )
        if reporter is not None:
            reporter.write_line(message)
