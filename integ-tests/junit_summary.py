#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Turn the nightly run's JUnit report into a chat-notification payload.

Each ``nightly_integ_tests`` shard job writes ``integ-tests-report-<K>.xml``;
the ``nightly_integ_report`` job's ``after_script`` runs this over all of them
to build the JSON body it posts to Slack. Printing a
payload rather than posting it keeps the webhook URL — a bearer credential — out
of this process's arguments and out of Python entirely: the caller pipes the
output to ``curl``.

Usage (see .gitlab-ci.yml)::

    python integ-tests/junit_summary.py \\
        --report integ-tests-report-1.xml integ-tests-report-2.xml \\
        --status "$CI_JOB_STATUS" \\
        --job-url "$CI_JOB_URL" --pipeline-url "$CI_PIPELINE_URL" \\
        --commit "$CI_COMMIT_SHA" --branch "$CI_COMMIT_REF_NAME" \\
        --started "$CI_PIPELINE_CREATED_AT" > slack-payload.json

WHAT IT SAYS. One short message a night, because a long one is noise in the
channel. A pass is two lines: the headline (branch, commit, tests passed,
duration) and what ran and was skipped, plus a third when upstream_note.py says
the commit tested is behind the public develop. A failure is at most six: the headline
(which stage or shards failed, failed and passed counts), up to three lines
naming a failed test and why in a phrase, one line of cause from
failure_cause.py or the triage agent when there is one, and what ran. A skip
that ``--no-skips`` turned into a failure is counted as unexpected; every skip
left in the report is an opt-in or optional feature the run allows. Stack
traces, the agent's full reasoning and the stack's events are in the job
artifacts, behind the one link.

PAYLOAD SHAPE. The target is a Slack **Workflow Builder** webhook, not an
incoming webhook: installing a Slack app needs workspace-admin approval that a
workflow does not. The two take different bodies and the difference is silent.
An incoming webhook wants ``{"text": …, "blocks": […]}``; a Workflow Builder
trigger wants a FLAT object of string values whose keys are the variables
declared on the trigger, and ignores anything it does not recognise. So the four
keys below — ``status``, ``commit``, ``job_url``, ``summary`` — are a contract
with the workflow and must be declared there, as Text, under exactly these
names. Renaming one here without renaming it there posts a message with a blank
variable rather than failing. ``status`` carries the whole headline (which also
names the commit), ``summary`` the lines under it, and ``job_url`` the one link,
so the workflow's template is ``{{status}}``, ``{{summary}}`` and ``{{job_url}}``
on three lines.

The workflow's message template must not use Slack's ``<url|label>`` link syntax
or typed backticks and asterisks. Those are API mrkdwn: they render only in a
body sent by an app, and a message composed in Workflow Builder shows them
literally. Put ``{{job_url}}`` on its own line and Slack auto-links it, which is
why ``job_url`` is sent as a bare URL.

This runs in an ``after_script`` after a run that may have failed in any number
of ways, so it never raises: a missing, truncated or unparseable report produces
a payload that says so. A notification that reports "no report" is useful; a
traceback where the notification should have been is not.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# Slack rejects a whole message past 4000 characters rather than truncating it.
# The post is a few short lines by design, so this is only a backstop against a
# pathological report; the full detail is a click away in the pipeline.
_DEFAULT_MAX_CHARS = 1200

# Kept for the triage agent's brief (failure_agent.py reads ``message``): a
# pytest assertion message can be hundreds of lines of diff.
_MAX_FAILURE_CHARS = 240

# The post's own budgets. One message per night, read in a busy channel: a
# headline that says pass or fail, at most three lines naming what failed and
# why, one line of cause, and one line of what ran.
_MAX_FAILURES_LISTED = 3
_MAX_NAME_CHARS = 60
_MAX_REASON_CHARS = 110
_MAX_CAUSE_CHARS = 160
_MAX_NOTE_CHARS = 160

# The nightly builds the branch, deploys it, then tests it, and each of those is
# a separate job so that each gets its own freshly vended AWS credentials. Any
# of them can be the one that failed, and the notification has to say which --
# a message about a missing JUnit report would describe the symptom of a failed
# deploy rather than the deploy.
_PUBLISH_STAGE = "publish"
_DEPLOY_STAGE = "deploy"
_TESTS_STAGE = "tests"
STAGES = (_PUBLISH_STAGE, _DEPLOY_STAGE, _TESTS_STAGE)

#: The headline's name for the run. Another scheduled run that reports in the same
#: shape (the local deployment's, scripts/ci/local_deployment_nightly.py) names
#: itself with --title, and says what it ran with --ran.
DEFAULT_TITLE = "LMA nightly"


@dataclass
class _Failure:
    name: str
    kind: str  # "FAILED", "ERROR" or "SKIPPED"
    message: str
    # "lma", "environment" or "external": the lma_failure_kind property
    # (failure_kind.PROPERTY, written by failure_kind.mark), unset meaning LMA's own.
    group: str = "lma"
    # The speech engine a streamed meeting's record names, when the failure
    # message says (ws_stream_probe.no_segments_message): which engine produced
    # no text is the first thing to know about a stream that got no segments.
    engine: str | None = None
    # Which shard's report it came from, 1-based; None for a single report.
    shard: int | None = None

    @property
    def unexpected_skip(self) -> bool:
        """A skip that ``--no-skips`` turned into a failure (conftest.py)."""
        return "skipped under --no-skips" in self.message


#: The failure kinds, in the order the post lists them. LMA's own come first:
#: they are the ones that say the branch is broken. The other two need someone
#: to fix the run or wait out a platform, not the code, and are tagged so.
_GROUP_TAGS = {
    "lma": "",
    "environment": " [run setup]",
    "external": " [meeting platform]",
}


#: The JUnit property the kinds are read from: failure_kind.PROPERTY, which
#: the tests write (failure_kind.py; this module needs no pytest to import).
FAILURE_KIND_PROPERTY = "lma_failure_kind"


def _group_of(case: ET.Element, message: str) -> str:
    for prop in case.iter("property"):
        if prop.get("name") == FAILURE_KIND_PROPERTY and prop.get("value") in _GROUP_TAGS:
            return prop.get("value") or "lma"
    # A report written before the property existed still says why.
    if "skipped under --no-skips" in message:
        return "environment"
    return "lma"


# How ws_stream_probe.no_segments_message names the engine (#1671).
_ENGINE_NAMED = re.compile(r"record names (.+?) as the engine")
_ENGINE_NONE = "names no transcription engine"


def _engine_of(text: str) -> str | None:
    match = _ENGINE_NAMED.search(text)
    if match:
        return match.group(1)
    if _ENGINE_NONE in text:
        return "none recorded"
    return None


@dataclass
class _Case:
    """One test and how it ended, in the order pytest ran it."""

    name: str
    outcome: str  # "passed", "failed", "error" or "skipped"
    module: str = ""
    duration: float = 0.0


@dataclass
class _Report:
    """What the JUnit XML says, or why it could not be read."""

    total: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    duration: float = 0.0
    detail: list[_Failure] = field(default_factory=list)
    cases: list[_Case] = field(default_factory=list)
    problem: str | None = None
    # Reports that could not be read, when others could. The run is summarised
    # from the readable ones, and these say what the summary is missing.
    gaps: list[str] = field(default_factory=list)
    # How many reports (shard jobs) this was merged from, and which of them
    # (1-based) left no readable report.
    shards: int = 1
    missing_shards: list[int] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return max(self.total - self.failures - self.errors - self.skipped, 0)

    @property
    def failed(self) -> list[_Failure]:
        return [failure for failure in self.detail if failure.kind != "SKIPPED"]


def _text_of(element: ET.Element) -> str:
    """The most informative text a failure element carries.

    pytest puts a one-line summary in ``message=`` and the full traceback in the
    element body. The attribute is the better choice for a chat message, but it
    is absent on some writers, so fall back to the body.
    """
    message = (element.get("message") or "").strip()
    if message:
        return message
    return (element.text or "").strip()


def _first_lines(text: str, limit: int = _MAX_FAILURE_CHARS) -> str:
    """Collapse a traceback to its leading, most identifying part."""
    collapsed = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(collapsed) > limit:
        return collapsed[:limit].rstrip() + " …"
    return collapsed


def _clip(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters, cut at a word where it can be."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:—-") + "…"


def _read_optional(path: str | None) -> str | None:
    """Read a file that may legitimately not be there.

    The triage agent is advisory: it is opt-in, it can be disabled, and it
    returns nothing when it cannot finish. All three cases have to leave the
    notification intact rather than turning an informative failure report into
    a traceback from the thing reporting it.
    """
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _agent_reports(paths: list[str] | None) -> list[str | None]:
    """The triage agents' reports, one per shard in shard order, None where absent."""
    return [text.strip() or None if text else None for text in map(_read_optional, paths or [])]


def parse_report(path: Path) -> _Report:
    """Read a pytest JUnit XML report. Never raises; sets ``problem`` instead."""
    if not path.is_file():
        return _Report(
            problem=(
                f"No JUnit report at {path} — the run failed before pytest produced "
                "one (credential setup, dependency install, or the job timing out). "
                "The job log has the reason."
            )
        )
    try:
        root = ET.parse(path).getroot()  # noqa: S314 - our own CI's output
    except ET.ParseError as exc:
        return _Report(problem=f"Could not parse {path}: {exc}. See the job log.")

    # pytest writes <testsuites><testsuite>…</testsuite></testsuites>; some
    # versions and other writers emit a bare <testsuite>. Accept both.
    suites = list(root.iter("testsuite"))
    if not suites:
        return _Report(problem=f"{path} contains no test suite. See the job log.")

    report = _Report()
    for suite in suites:
        report.total += int(suite.get("tests") or 0)
        report.failures += int(suite.get("failures") or 0)
        report.errors += int(suite.get("errors") or 0)
        report.skipped += int(suite.get("skipped") or 0)
        report.duration += float(suite.get("time") or 0.0)

        for case in suite.iter("testcase"):
            name = case.get("name") or "(unnamed test)"
            outcome = "passed"
            for tag, kind in (("failure", "FAILED"), ("error", "ERROR"), ("skipped", "SKIPPED")):
                for element in case.findall(tag):
                    outcome = kind.lower()
                    text = _text_of(element)
                    message = _first_lines(text)
                    report.detail.append(
                        _Failure(
                            name=name,
                            kind=kind,
                            message=message,
                            group=_group_of(case, message) if kind != "SKIPPED" else "lma",
                            engine=_engine_of(text) if kind != "SKIPPED" else None,
                        )
                    )
            report.cases.append(
                _Case(
                    name=name,
                    outcome=outcome,
                    module=case.get("classname") or "",
                    duration=float(case.get("time") or 0.0),
                )
            )
    return report


def merge_reports(reports: list[_Report]) -> _Report:
    """One report for a run that the scheduled pipeline split into shard jobs.

    The reports are the shards' in shard order. Totals are summed, each failure
    remembers its shard, and the cases are kept in shard order. When no shard's
    report could be read, the result carries every shard's ``problem``; when
    only some could, their problems become ``gaps``, so the summary counts what
    ran and still says which part of the suite has no result.
    """
    if len(reports) == 1:
        return reports[0]
    readable = [(i, r) for i, r in enumerate(reports, start=1) if not r.problem]
    missing = [i for i, r in enumerate(reports, start=1) if r.problem]
    if not readable:
        return _Report(
            problem="\n".join(r.problem or "" for r in reports),
            shards=len(reports),
            missing_shards=missing,
        )
    merged = _Report(
        gaps=[reports[i - 1].problem or "" for i in missing],
        shards=len(reports),
        missing_shards=missing,
    )
    for index, report in readable:
        merged.total += report.total
        merged.failures += report.failures
        merged.errors += report.errors
        merged.skipped += report.skipped
        merged.duration += report.duration
        for failure in report.detail:
            failure.shard = index
        merged.detail.extend(report.detail)
        merged.cases.extend(report.cases)
        merged.gaps.extend(report.gaps)
    return merged


def _duration(seconds: float) -> str:
    """"95s" under two minutes, "75 min" under two hours, "2 h 5 min" above."""
    if seconds < 120:
        return f"{seconds:.0f}s"
    minutes = round(seconds / 60)
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def _elapsed(started: str | None, now: datetime | None) -> float | None:
    """Seconds since ``started`` (ISO 8601, as $CI_PIPELINE_CREATED_AT), or None."""
    if not started:
        return None
    try:
        begun = datetime.fromisoformat(started.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if begun.tzinfo is None:
        begun = begun.replace(tzinfo=timezone.utc)
    seconds = ((now or datetime.now(timezone.utc)) - begun).total_seconds()
    return seconds if seconds >= 0 else None


# The pieces of a failure message that only repeat what the bullet already
# says: the exception class, and the rewritten-skip preamble.
_EXCEPTION_PREFIX = re.compile(r"^(?:[\w.]+\.)?\w*(?:Error|Exception|Failed)\w*:\s*")
_NO_SKIPS = re.compile(r"skipped under --no-skips[^:]*:\s*(.*)", re.S)
_SKIP_REASON = re.compile(r"Skipped: ([^'\"]+)")


def _reason(failure: _Failure) -> str:
    """Why one test failed, in a phrase: the first sentence of its message."""
    text = failure.message.replace(" …", "")
    if failure.unexpected_skip:
        match = _NO_SKIPS.search(text)
        inner = match.group(1) if match else ""
        quoted = _SKIP_REASON.search(inner)
        why = (quoted.group(1) if quoted else inner).strip(" '\")(")
        return _clip(f"unexpected skip: {why}" if why else "unexpected skip", _MAX_REASON_CHARS)
    text = _EXCEPTION_PREFIX.sub("", text)
    # The first sentence, or the part before a dash that starts an explanation.
    first = re.split(r"(?<=[^.\s]{2})\. | — ", text, maxsplit=1)[0]
    if failure.engine:
        engine = f" (engine: {failure.engine})"
        return _clip(first, _MAX_REASON_CHARS - len(engine)) + engine
    return _clip(first or "no message", _MAX_REASON_CHARS)


def _bullets(report: _Report, limit: int = _MAX_FAILURES_LISTED) -> list[str]:
    """At most ``limit`` lines naming what failed and why, LMA's own first."""
    order = list(_GROUP_TAGS)
    shown = sorted(report.failed, key=lambda failure: order.index(failure.group))
    lines = [
        f"• shard {shard} — no test report (the job ended before pytest wrote one)"
        for shard in report.missing_shards
    ]
    lines += [
        f"• {_clip(failure.name, _MAX_NAME_CHARS)} — {_reason(failure)}{_GROUP_TAGS[failure.group]}"
        for failure in shown
    ]
    if len(lines) > limit:
        more = len(lines) - (limit - 1)
        # The kinds the cut hides, so a run-setup failure is never only a count.
        hidden = shown[max(limit - 1 - len(report.missing_shards), 0) :]
        tags = [
            f"{count} {label}"
            for group, label in (("environment", "run setup"), ("external", "meeting platform"))
            if (count := sum(1 for failure in hidden if failure.group == group))
        ]
        kinds = f" ({', '.join(tags)})" if tags else ""
        lines = lines[: limit - 1] + [f"• +{more} more{kinds} — see the test report"]
    return lines


def _cause_line(cause: str | None, agent_report: str | list[str | None] | None) -> str | None:
    """One line of why, from failure_cause.py or the triage agent, or None.

    failure_cause.py writes a stack state line, then the failed resources as
    "• Resource: reason" lines, or the decisive lines of the job log; the first
    failed resource is the cause (with the first line failure_cause quoted
    under it for a failed in-stack build: the failed build phase, or the
    build's log). Without one, it is a line of the job's log (see
    ``_log_cause_line``). The agent writes "ROOT CAUSE: …"; one that says "not
    determined" is no cause. Given
    one agent report per shard, the first with a cause is quoted and its shard
    named, since the post may list failures from several.
    """
    if cause and cause.strip():
        raw = [line for line in cause.splitlines() if line.strip()]
        lines = [line.strip() for line in raw]
        resource = None
        for index, line in enumerate(raw):
            if line.startswith("•"):
                resource = line[1:].strip()
                # The indented line under a failed in-stack build is the
                # build log's own reason, which says more than "did not complete".
                if index + 1 < len(raw) and raw[index + 1].startswith("    "):
                    resource += f" — {raw[index + 1].strip()}"
                break
        picked = resource or _log_cause_line(lines) or lines[0]
        return _clip(f"Cause: {picked}", _MAX_CAUSE_CHARS)
    reports = agent_report if isinstance(agent_report, list) else [agent_report]
    for shard, text in enumerate(reports, start=1):
        for line in (text or "").splitlines():
            match = re.match(r"\s*ROOT CAUSE:\s*(.*)", line)
            found = (match.group(1) if match else "").strip()
            if found and not found.strip(" \"'.").lower().startswith("not determined"):
                source = f"triage agent, shard {shard}" if len(reports) > 1 else "triage agent"
                return _clip(f"Cause ({source}): {found}", _MAX_CAUSE_CHARS)
    return None


# failure_cause.describe's line for a resumed rollback that failed again: the
# one thing in a log cause that says waiting for the next night will not help.
_NEEDS_A_PERSON = "it needs a person"


def _log_cause_line(lines: list[str]) -> str | None:
    """The line of a log-sourced cause to quote.

    failure_cause.log_cause keeps the LAST decisive lines, because a failure's
    final lines name what finally gave up, and marks any it dropped with
    "… N earlier lines". So: the needs-a-person line when there is one, else
    the last decisive line that is not make's own generic "make: ***" echo.
    """
    for line in lines:
        if _NEEDS_A_PERSON in line:
            return line
    candidates = [
        line
        for line in lines
        if not line.startswith(("Stack is ", "…")) and not line.endswith(":")
    ]
    specific = [line for line in candidates if not line.startswith("make: *** ")]
    return (specific or candidates or [None])[-1]


_STACK_STATE = re.compile(r"Stack is ([A-Z_]+)")


def _ran_line(report: _Report, stage: str, cause: str | None, ran: str | None = None) -> str:
    """What ran and what was skipped, in one line.

    ``ran`` names the steps of a run that is not the integration nightly; its
    skips are then steps left out after an earlier one failed.
    """
    if ran and stage == _TESTS_STAGE:
        if report.problem:
            return f"Ran: {ran} · no test report to count skips from"
        return f"Ran: {ran}" + (f" · Not run: {report.skipped}" if report.skipped else "")
    if stage == _PUBLISH_STAGE:
        return "Ran: publish (failed) · Not run: deploy, tests (the stack is unchanged)"
    if stage == _DEPLOY_STAGE:
        state = _STACK_STATE.search(cause or "")
        left = f"; stack left {state.group(1)}" if state else ""
        return f"Ran: publish, deploy (failed{left}) · Not run: tests"
    shards = f" ({report.shards} shards)" if report.shards > 1 else ""
    ran = f"Ran: publish, deploy, tests{shards}"
    if report.problem:
        return f"{ran} · no test report to count skips from"
    unexpected = sum(1 for failure in report.failed if failure.unexpected_skip)
    return f"{ran} · Skipped: {report.skipped} opt-in ({unexpected} unexpected)"


def _commit_label(branch: str | None, commit: str | None) -> str:
    short = (commit or "unknown")[:8]
    return f"{branch} {short}" if branch else short


def _failed_where(report: _Report, stage: str) -> str:
    """"tests (shards 2, 3)": the stage, and which shards when there are several."""
    if stage != _TESTS_STAGE or report.shards <= 1:
        return stage
    shards = sorted({f.shard for f in report.failed if f.shard} | set(report.missing_shards))
    if not shards:
        return stage
    label = "shard" if len(shards) == 1 else "shards"
    return f"{stage} ({label} {', '.join(map(str, shards))})"


def build_message(
    report: _Report,
    *,
    status: str,
    commit: str = "",
    branch: str | None = None,
    stage: str = _TESTS_STAGE,
    agent_report: str | list[str | None] | None = None,
    cause: str | None = None,
    note: str | None = None,
    started: str | None = None,
    now: datetime | None = None,
    title: str = DEFAULT_TITLE,
    ran: str | None = None,
) -> tuple[str, list[str], bool]:
    """The headline, the lines under it, and whether this is a failure post.

    A pass is two lines: the headline, and what ran and was skipped; a note
    about a stale commit adds a third, because testing old code is worth
    saying. A failure is at most six: the headline, up to three lines naming
    what failed and why (two when the note takes a line), a line of cause when
    there is one, and what ran.
    """
    normalised = (status or "").strip().lower()
    canceled = normalised in ("canceled", "cancelled")
    where = _commit_label(branch, commit)
    failed_count = report.failures + report.errors
    note_line = _clip(note, _MAX_NOTE_CHARS) if note and note.strip() else None

    if stage != _TESTS_STAGE:
        # A stage before the tests failed (only failures post from there): no
        # report exists, and its absence is not the news.
        verb = "canceled" if canceled else "failed"
        icon = "⚠️" if canceled else "❌"
        headline = f"{icon} {title} {verb} at {stage} — {where} · no tests ran"
        lines = [line for line in (_cause_line(cause, None), note_line) if line]
        return headline, lines + [_ran_line(report, stage, cause)], True

    clean = (
        normalised == "success"
        and not report.problem
        and not report.gaps
        and not failed_count
        and report.total > 0
    )
    if clean:
        took = _elapsed(started, now)
        duration = _duration(took if took is not None else report.duration)
        headline = f"✅ {title} passed — {where} · {report.passed} passed · {duration}"
        ran_line = _ran_line(report, stage, None, ran)
        return headline, [line for line in (ran_line, note_line) if line], False

    if report.problem:
        counts = "no test results"
    elif report.total == 0:
        counts = "no tests collected"
    else:
        counts = f"{failed_count} failed / {report.passed} passed"
    if failed_count and not report.problem and not report.gaps and all(
        failure.group != "lma" for failure in report.failed
    ):
        counts += " (run setup or meeting platform only)"
    if canceled:
        headline = f"⚠️ {title} canceled at {_failed_where(report, stage)} — {where} · {counts}"
    elif normalised == "success":
        # The job and its report disagree; say so rather than post green.
        headline = f"⚠️ {title} passed, but its report does not — {where} · {counts}"
    else:
        headline = f"❌ {title} failed at {_failed_where(report, stage)} — {where} · {counts}"

    if report.problem:
        bullets = [
            "• no report from the run (it ended before writing one)"
            if ran
            else "• no test report from any shard (the jobs ended before pytest wrote one)"
        ]
    elif report.total == 0:
        bullets = ["• the suite collected no tests: check the pytest invocation and the stack name"]
    else:
        # One fewer when the note takes a line, so the post stays inside six.
        bullets = _bullets(report, _MAX_FAILURES_LISTED - (1 if note_line else 0))
    lines = bullets + [
        line for line in (_cause_line(None, agent_report), note_line) if line
    ]
    return headline, lines + [_ran_line(report, stage, None, ran)], True


def build_summary(report: _Report, **kwargs) -> str:
    """The lines under the headline, as the ``summary`` variable carries them."""
    kwargs.setdefault("status", "success" if kwargs.pop("ok", True) else "failed")
    max_chars = kwargs.pop("max_chars", _DEFAULT_MAX_CHARS)
    _, lines, _ = build_message(report, **kwargs)
    body = "\n".join(lines)
    return body if len(body) <= max_chars else _clip(body, max_chars)


def build_payload(
    report: _Report,
    *,
    status: str,
    job_url: str,
    commit: str,
    pipeline_url: str = "",
    branch: str | None = None,
    stage: str = _TESTS_STAGE,
    agent_report: str | list[str | None] | None = None,
    cause: str | None = None,
    note: str | None = None,
    started: str | None = None,
    now: datetime | None = None,
    max_chars: int = _DEFAULT_MAX_CHARS,
    title: str = DEFAULT_TITLE,
    ran: str | None = None,
) -> dict[str, str]:
    """Build the flat, all-string object a Workflow Builder trigger accepts.

    ``status`` carries the headline, ``summary`` the lines under it, and
    ``job_url`` the one link: the pipeline on a pass, its test report when
    tests failed, and the failed job when a stage before the tests failed,
    because that job's log is where its reason is.
    """
    headline, lines, failed = build_message(
        report,
        status=status,
        commit=commit,
        branch=branch,
        stage=stage,
        agent_report=agent_report,
        cause=cause,
        note=note,
        started=started,
        now=now,
        title=title,
        ran=ran,
    )
    if not pipeline_url or stage != _TESTS_STAGE:
        link = job_url or pipeline_url
    else:
        link = f"{pipeline_url.rstrip('/')}/test_report" if failed else pipeline_url
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[: max_chars - 1].rstrip() + "…"
    return {
        "status": headline,
        "commit": (commit or "unknown")[:8],
        "job_url": link or "",
        "summary": body,
    }


def main(argv: list[str] | None = None) -> int:
    """Print the notification payload as JSON; returns a process exit code."""
    args_parser = argparse.ArgumentParser(description="Summarise a JUnit report for chat.")
    args_parser.add_argument(
        "--report",
        nargs="+",
        default=["integ-tests-report.xml"],
        help=(
            "Path to the pytest JUnit XML, or one per shard job in shard order; "
            "they are summarised as one run (default: integ-tests-report.xml)."
        ),
    )
    args_parser.add_argument(
        "--status",
        default="",
        help="Job status, e.g. $CI_JOB_STATUS. Anything but 'success' reads as failed.",
    )
    args_parser.add_argument("--job-url", default="", help="Job URL, e.g. $CI_JOB_URL.")
    args_parser.add_argument(
        "--pipeline-url",
        default="",
        help="Pipeline URL, e.g. $CI_PIPELINE_URL: the link for the tests stage's post.",
    )
    args_parser.add_argument("--commit", default="", help="Commit SHA, e.g. $CI_COMMIT_SHA.")
    args_parser.add_argument(
        "--branch", default="", help="Branch tested, e.g. $CI_COMMIT_REF_NAME, for the headline."
    )
    args_parser.add_argument(
        "--started",
        default="",
        help=(
            "When the pipeline started, e.g. $CI_PIPELINE_CREATED_AT: a pass gives "
            "the night's duration from it, else the reports' test time."
        ),
    )
    args_parser.add_argument(
        "--stage",
        default=_TESTS_STAGE,
        choices=STAGES,
        help=(
            "Which stage of the nightly is reporting. Anything but "
            f"'{_TESTS_STAGE}' means the run failed before the tests, and the "
            "post names that stage instead of summarising a report that was "
            f"never written (default: {_TESTS_STAGE})."
        ),
    )
    args_parser.add_argument(
        "--agent-report",
        nargs="+",
        default=None,
        help=(
            "Paths to the triage agents' reports, one per shard. Its ROOT CAUSE "
            "line becomes the post's cause line; a missing or empty file is "
            "not an error, because the agent is advisory and may not have run."
        ),
    )
    args_parser.add_argument(
        "--cause",
        default=None,
        help=(
            "Path to the reason a publish or deploy failed, from "
            "failure_cause.py. Its first failed resource or decisive log line "
            "becomes the cause line; ignored for the tests stage."
        ),
    )
    args_parser.add_argument(
        "--note",
        default=None,
        help=(
            "Path to a line about the commit tested (upstream_note.py), shown "
            "when the file exists and is non-empty."
        ),
    )
    args_parser.add_argument(
        "--title",
        default=DEFAULT_TITLE,
        help=f"The run's name in the headline (default: {DEFAULT_TITLE!r}).",
    )
    args_parser.add_argument(
        "--ran",
        default=None,
        help=(
            "What a run other than the integration nightly ran, for the line under "
            "the headline, e.g. 'build, smoke, Virtual Participant'."
        ),
    )
    args_parser.add_argument(
        "--max-chars",
        type=int,
        default=_DEFAULT_MAX_CHARS,
        help=f"Cap on the summary (default: {_DEFAULT_MAX_CHARS}).",
    )
    args = args_parser.parse_args(argv)

    stage = args.stage
    payload = build_payload(
        merge_reports([parse_report(Path(path)) for path in args.report]),
        status=args.status,
        job_url=args.job_url,
        pipeline_url=args.pipeline_url,
        commit=args.commit,
        branch=args.branch or None,
        stage=stage,
        agent_report=_agent_reports(args.agent_report),
        cause=_read_optional(args.cause) if stage != _TESTS_STAGE else None,
        note=_read_optional(args.note),
        started=args.started or None,
        max_chars=args.max_chars,
        title=args.title,
        ran=args.ran,
    )
    json.dump(payload, sys.stdout)
    # The same thing in readable form, on stderr so it cannot contaminate the
    # payload being piped to curl. This is what makes the job log end with the
    # run's result rather than with pytest's last line, including on the runs
    # where no webhook is configured and nothing is posted anywhere.
    print(f"{payload['status']}\n{payload['summary']}\n{payload['job_url']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
