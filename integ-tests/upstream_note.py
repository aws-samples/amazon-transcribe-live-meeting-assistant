# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Say when the nightly tested a commit the public repository's develop has moved past.

The nightly runs from this GitLab project's ``develop``, which is brought up to
date by push. When nobody pushes, the nightly keeps building, deploying and
testing the same old commit and reports on it as if it were current. This
writes one line for the Slack post when the public ``develop`` holds commits
the tested one lacks and the oldest of them is more than ``--lag-hours`` old,
so a run on stale code says so. It never fails the job: anything it cannot
read means no line.

    python3 integ-tests/upstream_note.py --tested "$CI_COMMIT_SHA" --out upstream-note.txt
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

UPSTREAM_URL = "https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant.git"
UPSTREAM_BRANCH = "develop"
#: How far back to fetch. Enough to reach a tested commit weeks behind.
FETCH_DEPTH = 500
#: A commit merged an hour before the schedule fired is not a lag.
DEFAULT_LAG_HOURS = 24.0


def lag_note(
    tested: str,
    upstream: str,
    missing_commit_times: list[int],
    *,
    tested_on_upstream: bool,
    now: float,
    lag_hours: float = DEFAULT_LAG_HOURS,
) -> str:
    """The line for the post, or "" when the tested commit is current enough.

    ``missing_commit_times`` are the committer times (epoch seconds) of the
    upstream commits the tested one lacks.
    """
    if not upstream or tested == upstream:
        return ""
    if not tested_on_upstream:
        return (
            f"⚠️ This run tested {tested[:8]}, which is not on the public {UPSTREAM_BRANCH} "
            f"(at {upstream[:8]}): GitLab's {UPSTREAM_BRANCH} has commits of its own."
        )
    if not missing_commit_times:
        return ""
    age_hours = (now - min(missing_commit_times)) / 3600
    if age_hours <= lag_hours:
        return ""
    count = len(missing_commit_times)
    age = f"{age_hours / 24:.0f} days" if age_hours >= 48 else f"{age_hours:.0f} hours"
    return (
        f"⚠️ This run tested {tested[:8]}; the public {UPSTREAM_BRANCH} is {count} "
        f"commit{'s' if count != 1 else ''} ahead (at {upstream[:8]}), the oldest of them "
        f"{age} old. Push {UPSTREAM_BRANCH} to GitLab, or the nightly keeps testing old code."
    )


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=120, check=False)


def read_upstream(tested: str, url: str, branch: str) -> tuple[str, list[int], bool] | None:
    """(upstream head, committer times of the commits tested lacks, tested is on upstream)."""
    if _git("fetch", "--quiet", f"--depth={FETCH_DEPTH}", url, branch).returncode != 0:
        return None
    head = _git("rev-parse", "FETCH_HEAD")
    if head.returncode != 0:
        return None
    upstream = head.stdout.strip()
    if upstream == tested:
        return upstream, [], True
    on_upstream = _git("merge-base", "--is-ancestor", tested, upstream).returncode == 0
    if not on_upstream:
        return upstream, [], False
    log = _git("log", "--format=%ct", upstream, f"^{tested}")
    if log.returncode != 0:
        return None
    return upstream, [int(line) for line in log.stdout.split() if line.isdigit()], True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Say when the nightly tested an old commit.")
    parser.add_argument("--tested", required=True, help="The commit this run tested, e.g. $CI_COMMIT_SHA.")
    parser.add_argument("--out", required=True, help="Where to write the line; left empty when there is none.")
    parser.add_argument("--url", default=UPSTREAM_URL)
    parser.add_argument("--branch", default=UPSTREAM_BRANCH)
    parser.add_argument("--lag-hours", type=float, default=DEFAULT_LAG_HOURS)
    args = parser.parse_args(argv)

    note = ""
    try:
        read = read_upstream(args.tested, args.url, args.branch)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"upstream-note: could not read {args.url}: {error}", file=sys.stderr)
        read = None
    if read is not None:
        upstream, times, on_upstream = read
        note = lag_note(
            args.tested,
            upstream,
            times,
            tested_on_upstream=on_upstream,
            now=time.time(),
            lag_hours=args.lag_hours,
        )
    Path(args.out).write_text(note + ("\n" if note else ""))
    print(f"upstream-note: {note or 'tested commit is current'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
