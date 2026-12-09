# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Fast-forward this GitLab project's develop to the public GitHub repository's.

Run by the ``sync_develop`` job on a GitLab pipeline schedule (SYNC_DEVELOP=true;
see docs/scheduled-integration-tests.md). The nightly tests GitLab's develop,
which otherwise moves only when someone pushes it; GitLab pull mirroring is not
available on this instance.

Only ever a fast-forward. When GitLab's develop holds commits the public one
lacks, nothing is pushed and the job fails, naming them, so a person decides.

    python3 scripts/ci/sync_develop.py --push-url "$PUSH_URL"
"""

from __future__ import annotations

import argparse
import subprocess
import sys

UPSTREAM_URL = "https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant.git"
BRANCH = "develop"
#: How far back each side is fetched; enough for the merge base of a branch weeks behind.
FETCH_DEPTH = 1000


def decide(gitlab: str, upstream: str, *, gitlab_is_ancestor: bool) -> str:
    """``in-sync``, ``fast-forward`` or ``diverged``."""
    if gitlab == upstream:
        return "in-sync"
    return "fast-forward" if gitlab_is_ancestor else "diverged"


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=300, check=check)


def _fetch(url: str, ref: str) -> str:
    _git("fetch", "--quiet", f"--depth={FETCH_DEPTH}", url, f"+refs/heads/{BRANCH}:{ref}")
    return _git("rev-parse", ref).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fast-forward GitLab develop to GitHub develop.")
    parser.add_argument(
        "--push-url", required=True, help="This project's URL, with a token that may push."
    )
    parser.add_argument("--upstream-url", default=UPSTREAM_URL)
    parser.add_argument(
        "--dry-run", action="store_true", help="Say what would be done; push nothing."
    )
    args = parser.parse_args(argv)

    try:
        upstream = _fetch(args.upstream_url, "refs/sync/upstream")
        gitlab = _fetch(args.push_url, "refs/sync/gitlab")
    except subprocess.CalledProcessError as error:
        # stderr can carry the URL; the token in it is masked in the job log.
        print(f"sync-develop: fetch failed: {error.stderr.strip()}", file=sys.stderr)
        return 1
    is_ancestor = _git("merge-base", "--is-ancestor", gitlab, upstream, check=False).returncode == 0
    decision = decide(gitlab, upstream, gitlab_is_ancestor=is_ancestor)

    if decision == "in-sync":
        print(f"sync-develop: {BRANCH} is {gitlab[:9]} on both; nothing to do.")
        return 0
    if decision == "diverged":
        ahead = _git("log", "--oneline", f"{upstream}..{gitlab}", check=False).stdout.strip()
        print(
            f"sync-develop: GitLab's {BRANCH} ({gitlab[:9]}) has commits the public one "
            f"({upstream[:9]}) lacks, so it was not changed. Reconcile by hand:\n{ahead}",
            file=sys.stderr,
        )
        return 1
    count = _git("rev-list", "--count", f"{gitlab}..{upstream}").stdout.strip()
    print(f"sync-develop: {BRANCH} {gitlab[:9]} -> {upstream[:9]} ({count} commits).")
    if args.dry_run:
        return 0
    push = _git("push", "--quiet", args.push_url, f"{upstream}:refs/heads/{BRANCH}", check=False)
    if push.returncode != 0:
        print(f"sync-develop: push failed: {push.stderr.strip()}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
