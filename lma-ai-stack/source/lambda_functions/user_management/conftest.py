# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Puts the configuration layer on the path, as the Lambda runtime does, and
keeps every test's audit entries (lma_admin_audit) in memory.

The same file is in mcp_server_manager, oauth_manager, skills_manager and
user_management; each directory's tests run on their own, so keep the four
copies alike.
"""

import sys
from pathlib import Path

import pytest

LAYER = Path(__file__).resolve().parents[2] / "lambda_layers" / "configuration_layer"
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))

import lma_admin_audit  # noqa: E402  pylint: disable=import-error,wrong-import-position


class AuditTable:
    """Stands in for the DynamoDB client lma_admin_audit writes entries with."""

    def __init__(self) -> None:
        self.items: list = []

    def put_item(self, **kwargs) -> dict:
        self.items.append(kwargs)
        return {}


@pytest.fixture(autouse=True)
def audit_table(monkeypatch: pytest.MonkeyPatch) -> AuditTable:
    table = AuditTable()
    monkeypatch.setattr(lma_admin_audit, "default_client", lambda: table)
    return table
