# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for config_readers.py (no AWS: the clients are stubbed)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config_readers


class _Lambda:
    def __init__(self, variables: dict, fail: Exception | None = None) -> None:
        self.variables = dict(variables)
        self.updates: list[dict] = []
        self.fail = fail

    def get_function_configuration(self, FunctionName: str) -> dict:
        return {"Environment": {"Variables": dict(self.variables)}, "RevisionId": "r1"}

    def update_function_configuration(self, **kwargs) -> None:
        if self.fail:
            raise self.fail
        self.updates.append(kwargs)
        self.variables = kwargs["Environment"]["Variables"]

    def get_waiter(self, _name: str):
        return SimpleNamespace(wait=lambda **_: None)


class _Cfn:
    def describe_stack_resource(self, StackName: str, LogicalResourceId: str) -> dict:
        return {"StackResourceDetail": {"PhysicalResourceId": f"{StackName}/{LogicalResourceId}"}}


def _stack(lam: _Lambda):
    clients = {"lambda": lam, "cloudformation": _Cfn()}
    return SimpleNamespace(name="lma", session=SimpleNamespace(client=clients.__getitem__))


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.delenv(config_readers.SWITCH, raising=False)


def test_a_refresh_sets_the_marker_and_keeps_every_other_variable() -> None:
    lam = _Lambda({"LOG_LEVEL": "INFO", "TABLE": "t"})
    assert config_readers.refresh(_stack(lam), "CallEventProcessorFunction") is True
    (update,) = lam.updates
    assert update["FunctionName"] == "lma/AISTACK/CallEventProcessorFunction"
    assert update["RevisionId"] == "r1"
    variables = update["Environment"]["Variables"]
    assert variables["LOG_LEVEL"] == "INFO" and variables["TABLE"] == "t"
    assert config_readers.VARIABLE in variables


def test_clearing_removes_the_marker_and_is_itself_a_refresh() -> None:
    lam = _Lambda({"LOG_LEVEL": "INFO", config_readers.VARIABLE: "1"})
    assert config_readers.refresh(_stack(lam), "F", clear=True) is True
    (update,) = lam.updates
    assert update["Environment"]["Variables"] == {"LOG_LEVEL": "INFO"}


def test_clearing_a_function_never_refreshed_changes_nothing() -> None:
    lam = _Lambda({"LOG_LEVEL": "INFO"})
    assert config_readers.refresh(_stack(lam), "F", clear=True) is True
    assert lam.updates == []


def test_a_refresh_that_cannot_be_made_reports_false_and_raises_nothing() -> None:
    lam = _Lambda(
        {}, fail=ClientError({"Error": {"Code": "ResourceConflictException"}}, "UpdateFunctionConfiguration")
    )
    assert config_readers.refresh(_stack(lam), "F") is False


def test_the_switch_turns_refreshing_off(monkeypatch) -> None:
    monkeypatch.setenv(config_readers.SWITCH, "0")
    lam = _Lambda({})
    with mock.patch.object(config_readers, "_ai_stack_resource") as resolve:
        assert config_readers.refresh(_stack(lam), "F") is False
    resolve.assert_not_called()
    assert lam.updates == []
