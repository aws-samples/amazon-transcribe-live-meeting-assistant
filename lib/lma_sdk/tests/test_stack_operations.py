# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Unit tests for stack operations."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import botocore.exceptions
import pytest

from lma_sdk.exceptions import LMAResourceNotFoundError, LMAStackError
from lma_sdk.models.stack import StackStatusResult


class TestStackStatus:
    """Tests for stack.status()."""

    def test_status_returns_stack_info(self, client):
        """status() returns stack info when stack exists."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "test-lma-stack",
                    "StackId": "arn:aws:cloudformation:us-east-1:123:stack/test/abc",
                    "StackStatus": "CREATE_COMPLETE",
                    "StackStatusReason": "",
                    "CreationTime": datetime(2025, 1, 1, tzinfo=timezone.utc),
                    "Outputs": [
                        {
                            "OutputKey": "CloudFrontEndpoint",
                            "OutputValue": "https://d123.cloudfront.net",
                            "Description": "UI endpoint",
                        }
                    ],
                    "Parameters": [
                        {"ParameterKey": "AdminEmail", "ParameterValue": "admin@example.com"}
                    ],
                    "Tags": [{"Key": "Project", "Value": "LMA"}],
                }
            ]
        }

        result = client.stack.status()

        assert result.success is True
        assert result.exists is True
        assert result.stack.stack_name == "test-lma-stack"
        assert result.stack.status == "CREATE_COMPLETE"
        assert len(result.stack.outputs) == 1
        assert result.stack.outputs[0].key == "CloudFrontEndpoint"
        assert result.stack.parameters["AdminEmail"] == "admin@example.com"
        assert result.stack.tags["Project"] == "LMA"

    def test_status_stack_not_found(self, client):
        """status() returns exists=False when stack doesn't exist."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        error_response = {"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}
        mock_cfn.describe_stacks.side_effect = botocore.exceptions.ClientError(
            error_response, "DescribeStacks"
        )

        result = client.stack.status()

        assert result.success is True
        assert result.exists is False

    def test_status_no_stack_name(self, client_no_stack):
        """status() returns error when no stack name set."""
        result = client_no_stack.stack.status()
        assert result.success is False
        assert result.exists is False


class TestStackOutputs:
    """Tests for stack.outputs()."""

    def test_outputs_returns_dict(self, client):
        """outputs() returns dict keyed by output key."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "test-lma-stack",
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [
                        {"OutputKey": "Endpoint", "OutputValue": "https://example.com", "Description": "API"},
                        {"OutputKey": "BucketName", "OutputValue": "my-bucket", "Description": "S3"},
                    ],
                    "Parameters": [],
                    "Tags": [],
                }
            ]
        }

        outputs = client.stack.outputs()

        assert "Endpoint" in outputs
        assert outputs["Endpoint"].value == "https://example.com"
        assert "BucketName" in outputs

    def test_outputs_raises_when_not_found(self, client):
        """outputs() raises when stack doesn't exist."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        error_response = {"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}
        mock_cfn.describe_stacks.side_effect = botocore.exceptions.ClientError(
            error_response, "DescribeStacks"
        )

        with pytest.raises(LMAResourceNotFoundError):
            client.stack.outputs()


class TestStackDeploy:
    """Tests for stack.deploy()."""

    def test_deploy_creates_new_stack(self, client):
        """deploy() creates stack when it doesn't exist."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn

        # First call: stack doesn't exist
        error_response = {"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}
        mock_cfn.describe_stacks.side_effect = [
            botocore.exceptions.ClientError(error_response, "DescribeStacks"),
            # After create, status check returns complete
            {"Stacks": [{"StackName": "test-lma-stack", "StackId": "arn:id", "StackStatus": "CREATE_COMPLETE", "Outputs": [], "Parameters": [], "Tags": []}]},
        ]
        mock_cfn.get_waiter.return_value.wait.return_value = None

        result = client.stack.deploy(
            template_url="https://s3.amazonaws.com/bucket/template.yaml",
            wait=True,
        )

        mock_cfn.create_stack.assert_called_once()
        assert result.success is True

    def test_deploy_requires_template(self, client):
        """deploy() raises when no template provided."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        error_response = {"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}
        mock_cfn.describe_stacks.side_effect = botocore.exceptions.ClientError(
            error_response, "DescribeStacks"
        )

        with pytest.raises(LMAStackError, match="template_url or template_file"):
            client.stack.deploy()

    def test_deploy_update_uses_previous_values(self, client):
        """deploy() uses UsePreviousValue for params not explicitly provided on update."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn

        # Stack exists with AdminEmail and other parameters
        existing_stack = {
            "Stacks": [{
                "StackName": "test-lma-stack",
                "StackId": "arn:id",
                "StackStatus": "UPDATE_COMPLETE",
                "Outputs": [],
                "Parameters": [
                    {"ParameterKey": "AdminEmail", "ParameterValue": "admin@example.com"},
                    {"ParameterKey": "InstallDemoMode", "ParameterValue": "false"},
                ],
                "Tags": [],
            }]
        }
        mock_cfn.describe_stacks.return_value = existing_stack

        # Template summary returns same parameter keys
        mock_cfn.get_template_summary.return_value = {
            "Parameters": [
                {"ParameterKey": "AdminEmail"},
                {"ParameterKey": "InstallDemoMode"},
            ]
        }
        mock_cfn.update_stack.return_value = {"StackId": "arn:id"}
        mock_cfn.get_waiter.return_value.wait.return_value = None

        # Deploy without providing AdminEmail — should use UsePreviousValue
        result = client.stack.deploy(
            template_url="https://s3.amazonaws.com/bucket/template.yaml",
            wait=False,
        )

        mock_cfn.update_stack.assert_called_once()
        call_kwargs = mock_cfn.update_stack.call_args[1]
        params = call_kwargs["Parameters"]

        # Both params should use UsePreviousValue
        param_dict = {p["ParameterKey"]: p for p in params}
        assert param_dict["AdminEmail"]["UsePreviousValue"] is True
        assert param_dict["InstallDemoMode"]["UsePreviousValue"] is True
        assert "ParameterValue" not in param_dict["AdminEmail"]
        assert result.success is True

    def test_deploy_reports_that_an_unchanged_stack_was_not_changed(self, client):
        """A no-op update is a success, but it must not look like a deployment.

        CloudFormation refuses an update that would change nothing. That is the
        right outcome for an interactive deploy of an unchanged working copy, so
        it stays `success=True` — but a pipeline that deploys in order to test
        what it just built needs to tell the two apart. Reported as a separate
        flag rather than inferred from the message, which callers cannot branch
        on safely.
        """
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{
                "StackName": "test-lma-stack",
                "StackId": "arn:id",
                "StackStatus": "UPDATE_COMPLETE",
                "Outputs": [],
                "Parameters": [],
                "Tags": [],
            }]
        }
        mock_cfn.get_template_summary.return_value = {"Parameters": []}
        mock_cfn.exceptions.ClientError = botocore.exceptions.ClientError
        mock_cfn.update_stack.side_effect = botocore.exceptions.ClientError(
            {"Error": {"Code": "ValidationError",
                       "Message": "No updates are to be performed."}},
            "UpdateStack",
        )

        result = client.stack.deploy(
            template_url="https://s3.amazonaws.com/bucket/template.yaml",
            wait=False,
        )

        assert result.success is True
        assert result.changed is False, (
            "an update CloudFormation declined must report changed=False, or a "
            "pipeline cannot tell a deployment from a no-op"
        )

    def test_deploy_reports_a_real_update_as_changed(self, client):
        """The flag has to distinguish, so the ordinary path must set it true."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{
                "StackName": "test-lma-stack",
                "StackId": "arn:id",
                "StackStatus": "UPDATE_COMPLETE",
                "Outputs": [],
                "Parameters": [],
                "Tags": [],
            }]
        }
        mock_cfn.get_template_summary.return_value = {"Parameters": []}
        mock_cfn.update_stack.return_value = {"StackId": "arn:id"}

        result = client.stack.deploy(
            template_url="https://s3.amazonaws.com/bucket/template.yaml",
            wait=False,
        )

        assert result.success is True
        assert result.changed is True

    def test_deploy_update_overrides_only_provided_params(self, client):
        """deploy() overrides only explicitly provided params, keeps others as previous."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn

        existing_stack = {
            "Stacks": [{
                "StackName": "test-lma-stack",
                "StackId": "arn:id",
                "StackStatus": "UPDATE_COMPLETE",
                "Outputs": [],
                "Parameters": [
                    {"ParameterKey": "AdminEmail", "ParameterValue": "admin@example.com"},
                    {"ParameterKey": "InstallDemoMode", "ParameterValue": "false"},
                ],
                "Tags": [],
            }]
        }
        mock_cfn.describe_stacks.return_value = existing_stack
        mock_cfn.get_template_summary.return_value = {
            "Parameters": [
                {"ParameterKey": "AdminEmail"},
                {"ParameterKey": "InstallDemoMode"},
            ]
        }
        mock_cfn.update_stack.return_value = {"StackId": "arn:id"}

        # Deploy providing only InstallDemoMode — AdminEmail should use previous
        client.stack.deploy(
            template_url="https://s3.amazonaws.com/bucket/template.yaml",
            parameters={"InstallDemoMode": "true"},
            wait=False,
        )

        call_kwargs = mock_cfn.update_stack.call_args[1]
        params = call_kwargs["Parameters"]
        param_dict = {p["ParameterKey"]: p for p in params}

        # AdminEmail should use previous value
        assert param_dict["AdminEmail"]["UsePreviousValue"] is True
        # InstallDemoMode should use new value
        assert param_dict["InstallDemoMode"]["ParameterValue"] == "true"
        assert "UsePreviousValue" not in param_dict["InstallDemoMode"]

    def test_deploy_update_drops_deprecated_params(self, client):
        """deploy() drops params that exist in stack but not in new template."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn

        existing_stack = {
            "Stacks": [{
                "StackName": "test-lma-stack",
                "StackId": "arn:id",
                "StackStatus": "UPDATE_COMPLETE",
                "Outputs": [],
                "Parameters": [
                    {"ParameterKey": "AdminEmail", "ParameterValue": "admin@example.com"},
                    {"ParameterKey": "OldParam", "ParameterValue": "old-value"},
                ],
                "Tags": [],
            }]
        }
        mock_cfn.describe_stacks.return_value = existing_stack
        # New template doesn't have OldParam
        mock_cfn.get_template_summary.return_value = {
            "Parameters": [
                {"ParameterKey": "AdminEmail"},
            ]
        }
        mock_cfn.update_stack.return_value = {"StackId": "arn:id"}

        client.stack.deploy(
            template_url="https://s3.amazonaws.com/bucket/template.yaml",
            wait=False,
        )

        call_kwargs = mock_cfn.update_stack.call_args[1]
        params = call_kwargs["Parameters"]
        param_keys = [p["ParameterKey"] for p in params]

        assert "AdminEmail" in param_keys
        assert "OldParam" not in param_keys


class TestStackDelete:
    """Tests for stack.delete()."""

    def test_delete_succeeds(self, client):
        """delete() calls delete_stack and waits."""
        mock_cfn = MagicMock()
        client.session.client.return_value = mock_cfn
        mock_cfn.get_waiter.return_value.wait.return_value = None

        result = client.stack.delete()

        mock_cfn.delete_stack.assert_called_once_with(StackName="test-lma-stack")
        assert result.success is True

    def test_delete_no_stack_name(self, client_no_stack):
        """delete() raises when no stack name set."""
        with pytest.raises(LMAStackError, match="No stack name"):
            client_no_stack.stack.delete()


class TestStackLogGroups:
    """Tests for stack.get_log_groups()."""

    def test_get_log_groups(self, client):
        """get_log_groups() returns list of log group names."""
        mock_logs = MagicMock()
        client.session.client.return_value = mock_logs
        mock_logs.get_paginator.return_value.paginate.return_value = [
            {"logGroups": [
                {"logGroupName": "/test-lma-stack/lambda/FetchTranscript"},
                {"logGroupName": "/test-lma-stack/lambda/ProcessTranscript"},
            ]}
        ]

        groups = client.stack.get_log_groups()

        assert len(groups) == 2
        assert "/test-lma-stack/lambda/FetchTranscript" in groups


class TestMicrovmImageRetryable:
    """is_retryable_microvm_image_failure() tells a MicroVM image build failure apart."""

    @staticmethod
    def _analysis(*causes):
        from lma_sdk.models.stack import FailureAnalysis, FailureCause

        return FailureAnalysis(
            stack_name="LMA-T",
            root_causes=[
                FailureCause(resource=r, resource_type=t, reason=why, status="CREATE_FAILED", stack="LMA-T")
                for r, t, why in causes
            ],
        )

    def test_an_image_that_did_not_stabilize_is_retryable(self):
        from lma_sdk._core.stack import is_retryable_microvm_image_failure

        analysis = self._analysis(
            (
                "AsrMicrovmImage",
                "AWS::Lambda::MicrovmImage",
                "Resource of type 'AWS::Lambda::MicrovmImage' with identifier 'x' did not stabilize.",
            )
        )
        assert is_retryable_microvm_image_failure(analysis)

    def test_an_image_update_whose_microvm_did_not_start_is_retryable(self):
        from lma_sdk._core.stack import is_retryable_microvm_image_failure

        analysis = self._analysis(
            (
                "AsrMicrovmImage",
                "AWS::Lambda::MicrovmImage",
                "MicroVMImage update failed (version 40.0): MicroVM terminated before it started",
            )
        )
        assert is_retryable_microvm_image_failure(analysis)

    def test_another_root_cause_beside_the_image_is_not_retryable(self):
        from lma_sdk._core.stack import is_retryable_microvm_image_failure

        analysis = self._analysis(
            ("AsrMicrovmImage", "AWS::Lambda::MicrovmImage", "x did not stabilize."),
            ("WebAppBucket", "AWS::S3::Bucket", "already exists"),
        )
        assert not is_retryable_microvm_image_failure(analysis)

    def test_an_image_failure_for_another_reason_is_not_retryable(self):
        from lma_sdk._core.stack import is_retryable_microvm_image_failure

        analysis = self._analysis(
            ("AsrMicrovmImage", "AWS::Lambda::MicrovmImage", "Access denied for the build role"),
        )
        assert not is_retryable_microvm_image_failure(analysis)

    def test_no_root_cause_is_not_retryable(self):
        from lma_sdk._core.stack import is_retryable_microvm_image_failure

        assert not is_retryable_microvm_image_failure(self._analysis())
