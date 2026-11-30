# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What kind of failure a failed test is, for the nightly post's groups.

A failure is LMA's own unless a test says otherwise, where it knows:

``environment``
    The run lacks something the test needs: a variable, a secret, a
    dependency. ``--no-skips`` failures are tagged so in conftest.py; a fixture
    that finds its setup missing raises ``RunSetupGap``.
``external``
    A third-party meeting platform did not let the Virtual Participant in,
    after its retries. Tagged with ``mark`` on that path only: any other
    failure of a test that joins a real meeting is LMA's.

The kind is the JUnit property ``PROPERTY``, which junit_summary.py reads.
"""

from __future__ import annotations

import pytest

PROPERTY = "lma_failure_kind"
KINDS = ("environment", "external")


class RunSetupGap(pytest.fail.Exception):  # type: ignore[misc,name-defined]
    """``pytest.fail`` for setup the run lacks; tagged ``environment``."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, pytrace=False)


def mark(node: pytest.Item, kind: str) -> None:
    """Tag the test ``kind`` should it fail.

    On the item, not a report: pytest writes a case's properties from its
    teardown report, which copies the item's when it is made.
    """
    assert kind in KINDS, kind
    if (PROPERTY, kind) not in node.user_properties:
        node.user_properties.append((PROPERTY, kind))
