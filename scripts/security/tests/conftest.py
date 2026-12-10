# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Shared set-up for the security tooling's offline tests."""

import pytest


@pytest.fixture(autouse=True)
def _no_stack_from_the_environment(monkeypatch):
    """Keep each test to the stack and Region it passes itself.

    ``security_results.py`` reads ``STACK`` and ``REGION`` from the environment as
    the defaults of ``--stack-name`` and ``--region``, and ``make security-results
    STACK=<name>`` exports both to the static role checks it runs, which include
    this directory. A test calling ``main()`` would then read a real stack.
    """
    monkeypatch.delenv("STACK", raising=False)
    monkeypatch.delenv("REGION", raising=False)
