#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Transform the checkout's templates for AWS GovCloud (US) and lint them for us-gov-west-1.

The same transform and lint gate ``lma publish --govcloud`` runs over the
templates it uploaded (lma_sdk/_core/govcloud), applied here to the source
templates, so a template change that the GovCloud rules do not handle fails in
CI rather than in a GovCloud publish. Fails on a transform problem (a resource
the rules name that is gone, a reference left to something removed, a nested
stack's parameters or outputs that no longer match) and on any cfn-lint error
(E) for us-gov-west-1, which is where a resource type the Region does not offer
(E3006) shows. Warnings are counted, not failed on.

Usage: python scripts/ci/check_govcloud_templates.py [--output DIR] [--summary]
No AWS credentials or network access are needed.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "lib" / "lma_sdk"))

from lma_sdk._core.govcloud import publish as gov  # noqa: E402
from lma_sdk._core.govcloud.engine import TransformError  # noqa: E402
from lma_sdk._core.govcloud.transform import transform_sources  # noqa: E402


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--output", help="Write the transformed templates here (default: a temporary directory)."
    )
    parser.add_argument(
        "--summary", action="store_true", help="Print what the transform changed in each template."
    )
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="lma-govcloud-check-") as scratch:
        output = Path(args.output or scratch)
        try:
            tree = transform_sources(str(REPO), str(output))
        except TransformError as error:
            print(f"GovCloud transform failed:\n{error}", file=sys.stderr)
            return 1
        if args.summary:
            print("\n".join(tree.summary_lines()))
        paths = [str(output / location) for location in tree.nodes]
        try:
            lint = gov.lint_templates(paths)
        except gov.GovCloudPublishError as error:
            print(str(error), file=sys.stderr)
            return 1
        for error in lint.errors:
            print(error.replace(str(output) + "/", ""), file=sys.stderr)
        print(
            f"GovCloud templates: {len(paths)} transformed; cfn-lint --region {gov.LINT_REGION}: "
            f"{len(lint.errors)} error(s), {lint.warnings} warning(s)"
        )
        return 1 if lint.errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
