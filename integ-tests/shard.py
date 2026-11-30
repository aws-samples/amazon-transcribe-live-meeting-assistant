#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Split the integration suite into shards of similar running time.

The scheduled run's AWS credentials last one hour per job (see the
scheduled_integration section of .gitlab-ci.yml), so a suite longer than that
has to run as several jobs. ``pytest --shard K/N`` (conftest.py) keeps the
tests of shard K and deselects the rest.

Whole files are assigned, never single tests: a file's module fixtures (a
meeting it streams, a user it creates) are then set up once, in one job.

Files are placed longest first, each on the shard with the least time so far,
using the seconds per file in ``shard_weights.json``. A file missing from it,
such as one added since it was last refreshed, counts as the median file. The
split depends only on the collected file names and the weights, so every shard
job computes the same assignment and each file runs in exactly one shard.

Refresh the weights from the nightly's JUnit reports, which record each test's
time::

    python3 integ-tests/shard.py --update-weights integ-tests-report-*.xml
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

WEIGHTS_PATH = Path(__file__).resolve().with_name("shard_weights.json")

# Used only when the weights file is empty or absent.
_DEFAULT_WEIGHT = 30.0


def parse_shard(value: str) -> tuple[int, int]:
    """``"2/3"`` → ``(2, 3)``. Raises ValueError unless 1 <= K <= N."""
    index, sep, total = value.partition("/")
    if not sep:
        raise ValueError(f"--shard must be K/N, got {value!r}")
    k, n = int(index), int(total)
    if n < 1 or not 1 <= k <= n:
        raise ValueError(f"--shard must satisfy 1 <= K <= N, got {value!r}")
    return k, n


def load_weights(path: Path = WEIGHTS_PATH) -> dict[str, float]:
    """Seconds per test file, keyed by file name. Empty if the file is absent."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {str(name): float(seconds) for name, seconds in raw.items()}


def assign(files: list[str], shards: int, weights: dict[str, float]) -> dict[str, int]:
    """Map each file name to a shard number, 1-based.

    Longest-processing-time first: a sort by descending weight (ties broken by
    name, so the result does not depend on collection order), then each file
    on the currently lightest shard (ties to the lowest-numbered one).
    """
    known = [weights[f] for f in files if f in weights]
    fallback = statistics.median(known) if known else _DEFAULT_WEIGHT
    weight = {f: weights.get(f, fallback) for f in set(files)}

    loads = [0.0] * shards
    placed: dict[str, int] = {}
    for name in sorted(weight, key=lambda f: (-weight[f], f)):
        lightest = min(range(shards), key=lambda i: (loads[i], i))
        loads[lightest] += weight[name]
        placed[name] = lightest + 1
    return placed


def weights_from_reports(reports: list[Path]) -> dict[str, float]:
    """Seconds per file, summed over the test cases in the JUnit reports."""
    totals: dict[str, float] = {}
    for report in reports:
        root = ET.parse(report).getroot()  # noqa: S314 - our own CI's output
        for case in root.iter("testcase"):
            module = (case.get("classname") or "").split(".")[0]
            if module:
                name = f"{module}.py"
                totals[name] = totals.get(name, 0.0) + float(case.get("time") or 0.0)
    return totals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the shard weights from JUnit reports.")
    parser.add_argument(
        "--update-weights",
        nargs="+",
        type=Path,
        metavar="REPORT",
        required=True,
        help="JUnit reports to read; files they cover replace their entries in shard_weights.json.",
    )
    args = parser.parse_args(argv)

    weights = load_weights()
    weights.update({f: round(s) for f, s in weights_from_reports(args.update_weights).items()})
    WEIGHTS_PATH.write_text(json.dumps(dict(sorted(weights.items())), indent=2) + "\n")
    print(f"wrote {len(weights)} file weights to {WEIGHTS_PATH}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
