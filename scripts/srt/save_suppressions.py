#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Write the reviewed SRT decisions to ``.srt/suppressions.json`` in a stable order.

``make srt-save-suppressions`` runs this after triage: the ``suppressed``
entries of ``.srt/issues.json`` are written sorted by ``sort_key`` (scanner,
rule, path, line as a number, then the finding's text and first detection), so
that the same decisions always produce the same file and a diff shows only the
entries that changed. ``--check`` reports whether the committed file is already
in that order (``scripts/security/tests/test_srt_suppressions.py`` runs it).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ISSUES = Path(".srt/issues.json")
SUPPRESSIONS = Path(".srt/suppressions.json")


def _line(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return -1


def sort_key(entry: dict) -> tuple:
    """A total order: no two different entries compare equal unless identical."""
    return (
        str(entry.get("source") or ""),
        str(entry.get("check_id") or ""),
        str(entry.get("path") or ""),
        _line(entry.get("line")),
        str(entry.get("line") or ""),
        str(entry.get("issue") or ""),
        str(entry.get("firstDetectedAt") or ""),
        json.dumps(entry, sort_keys=True),
    )


def ordered(entries: list) -> list:
    return sorted(entries, key=sort_key)


def render(entries: list) -> str:
    return json.dumps(ordered(entries), indent=2) + "\n"


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--issues", type=Path, default=ISSUES)
    parser.add_argument("--out", type=Path, default=SUPPRESSIONS)
    parser.add_argument("--check", action="store_true", help="only check that --out is in order")
    args = parser.parse_args(argv)
    if args.check:
        current = args.out.read_text(encoding="utf-8")
        if render(json.loads(current)) != current:
            print(
                f"{args.out} is not in the stable order; run make srt-save-suppressions",
                file=sys.stderr,
            )
            return 1
        print(f"{args.out} is in the stable order")
        return 0
    if not args.issues.exists():
        print(f"ERROR: {args.issues} not found. Run 'make srt-scan' first.", file=sys.stderr)
        return 1
    entries = json.loads(args.issues.read_text(encoding="utf-8"))
    kept = [entry for entry in entries if entry.get("status") == "suppressed"]
    args.out.write_text(render(kept), encoding="utf-8")
    print(
        f"Wrote {len(kept)} decisions to {args.out} (from {len(entries)} entries in {args.issues})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
