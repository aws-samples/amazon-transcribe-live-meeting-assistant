# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""`lma deploy --wait` runs a deployment again when only a MicroVM image build failed."""

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from lma_cli.cli import main
from lma_sdk.exceptions import LMAStackError
from lma_sdk.models.stack import StackDeleteResult, StackDeployResult, StackMonitorResult

TEMPLATE = "https://s3.us-east-1.amazonaws.com/bucket/lma-main.yaml"


def _client(*, exists: bool, outcomes: list[str], image_failed: list[bool]) -> MagicMock:
    client = MagicMock()
    client.stack_name = "LMA-T"
    client.stack.check_in_progress.return_value = None
    client.stack.exists.return_value = exists
    operation = "UPDATE" if exists else "CREATE"
    client.stack.deploy.return_value = StackDeployResult(
        success=True, stack_name="LMA-T", status=f"{operation}_IN_PROGRESS", operation=operation
    )
    client.stack.monitor.side_effect = [
        StackMonitorResult(
            success=status.endswith("_COMPLETE") and "ROLLBACK" not in status,
            stack_name="LMA-T",
            operation=operation,
            status=status,
        )
        for status in outcomes
    ]
    client.stack.microvm_image_build_failed.side_effect = list(image_failed)
    client.stack.delete.return_value = StackDeleteResult(success=True, stack_name="LMA-T")
    return client


def _deploy(client: MagicMock, *extra: str):
    args = ["deploy", "--stack-name", "LMA-T", "--region", "us-east-1", "--template-url", TEMPLATE, "--wait"]
    if not client.stack.exists.return_value:
        args += ["--admin-email", "admin@example.com"]
    return CliRunner().invoke(main, [*args, *extra], obj={"client_factory": lambda **kw: client})


def test_a_create_whose_image_did_not_stabilize_is_deleted_and_created_again() -> None:
    client = _client(exists=False, outcomes=["ROLLBACK_COMPLETE", "CREATE_COMPLETE"], image_failed=[True])
    result = _deploy(client)
    assert result.exit_code == 0, result.output
    assert client.stack.deploy.call_count == 2
    client.stack.delete.assert_called_once_with(wait=True)
    assert "Running it again (attempt 2 of 3)" in result.output


def test_a_create_whose_rolled_back_stack_cannot_be_deleted_is_not_created_again() -> None:
    client = _client(exists=False, outcomes=["ROLLBACK_COMPLETE"], image_failed=[True])
    client.stack.delete.side_effect = LMAStackError("Delete failed for 'LMA-T': DELETE_FAILED")
    result = _deploy(client)
    assert result.exit_code == 1
    assert "Could not delete 'LMA-T' to create it again" in result.output
    assert client.stack.deploy.call_count == 1


def test_an_update_whose_image_did_not_stabilize_is_run_again_without_a_delete() -> None:
    client = _client(exists=True, outcomes=["UPDATE_ROLLBACK_COMPLETE", "UPDATE_COMPLETE"], image_failed=[True])
    result = _deploy(client)
    assert result.exit_code == 0, result.output
    assert client.stack.deploy.call_count == 2
    client.stack.delete.assert_not_called()


def test_another_failure_is_not_retried() -> None:
    client = _client(exists=True, outcomes=["UPDATE_ROLLBACK_COMPLETE"], image_failed=[False])
    result = _deploy(client)
    assert result.exit_code == 1
    assert client.stack.deploy.call_count == 1


def test_two_retries_by_default() -> None:
    client = _client(
        exists=True,
        outcomes=["UPDATE_ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "UPDATE_COMPLETE"],
        image_failed=[True, True],
    )
    result = _deploy(client)
    assert result.exit_code == 0, result.output
    assert client.stack.deploy.call_count == 3
    assert "Running it again (attempt 3 of 3)" in result.output


def test_retries_stop_at_the_default_limit() -> None:
    client = _client(
        exists=True,
        outcomes=["UPDATE_ROLLBACK_COMPLETE"] * 3,
        image_failed=[True, True, True],
    )
    result = _deploy(client)
    assert result.exit_code == 1
    assert client.stack.deploy.call_count == 3


def test_retries_stop_at_a_lower_limit() -> None:
    client = _client(
        exists=True,
        outcomes=["UPDATE_ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"],
        image_failed=[True, True],
    )
    result = _deploy(client, "--microvm-image-retries", "1")
    assert result.exit_code == 1
    assert client.stack.deploy.call_count == 2


@pytest.mark.parametrize("extra", [["--microvm-image-retries", "0"], ["--no-rollback"]])
def test_no_retry_when_turned_off_or_rollback_is_disabled(extra) -> None:
    client = _client(exists=False, outcomes=["ROLLBACK_COMPLETE"], image_failed=[True])
    result = _deploy(client, *extra)
    assert result.exit_code == 1
    assert client.stack.deploy.call_count == 1
    client.stack.delete.assert_not_called()
