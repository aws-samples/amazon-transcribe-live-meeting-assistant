# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meetings-table keys each function that erases a person's consent records may use (no AWS).

Erasing everything kept for a person (lma_consent.administration.erase) removes
their consents and names under ``pmc#<address>``, the names' search entries
(``acn#``), their requests to be added (``pmr#``, found through pointers under
``pmc#``) and writes an audit entry (``cnsaudit#``). Both functions that erase,
the advance consent resolver (an Admin's Delete all for this person) and user
management (deleting a user with their consent records), may use every one of
those leading keys.
"""

from __future__ import annotations

import pytest
from ai_stack_templates import flattened

ERASURE_KEYS = {"pmc#*", "acn#*", "pmr#*", "cnsaudit#*"}
ROLES = ("UserManagementFunctionExecutionRole", "AdvanceConsentResolverFunctionExecutionRole")


def _leading_keys(role: dict) -> set[str]:
    keys: set[str] = set()
    for policy in (role.get("Properties") or {}).get("Policies") or []:
        for statement in (policy.get("PolicyDocument") or {}).get("Statement") or []:
            actions = statement.get("Action") or []
            actions = [actions] if isinstance(actions, str) else actions
            if not any(a.endswith(("DeleteItem", "PutItem")) for a in actions):
                continue
            condition = (statement.get("Condition") or {}).get("ForAllValues:StringLike") or {}
            keys |= set(condition.get("dynamodb:LeadingKeys") or [])
    return keys


@pytest.mark.parametrize("role", ROLES)
def test_a_function_that_erases_may_write_every_key_an_erasure_removes(role: str) -> None:
    resources = flattened()["Resources"]
    assert role in resources, f"{role} is not in the AI stack"
    missing = ERASURE_KEYS - _leading_keys(resources[role])
    assert not missing, f"{role} cannot write {sorted(missing)}"
