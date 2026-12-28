# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""``lma publish --govcloud`` and ``lma deploy --govcloud``.

GovCloud is switched on in a ``us-gov-`` Region, refused in us-gov-east-1, built
from source only, and never falls back to the commercial template.
"""

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from lma_cli.cli import main

GOV_REGION = "us-gov-west-1"
GOV_URL = f"https://s3.{GOV_REGION}.amazonaws.com/lma-1-{GOV_REGION}/lma/lma-main-govcloud.yaml"
COMMERCIAL_URL = (
    f"https://s3.{GOV_REGION}.amazonaws.com/lma-1-{GOV_REGION}/lma/lma-main.yaml"
)


def _client(govcloud_url=GOV_URL):
    client = MagicMock()
    client.stack_name = "LMA"
    client.region = GOV_REGION
    client.stack.check_in_progress.return_value = None
    client.stack.exists.return_value = True
    client.publish.publish.return_value = MagicMock(
        success=True,
        template_url=COMMERCIAL_URL,
        govcloud_template_url=govcloud_url,
        govcloud_summary=["lma-main.yaml:", "  removed resources (1): X"],
        stack_results=[],
    )
    return client


def _invoke(args, tmp_path, client=None):
    client = client or _client()
    (tmp_path / "lma-main.yaml").write_text("Resources: {}\n")
    args = [a.replace("{src}", str(tmp_path)) for a in args]
    result = CliRunner().invoke(main, args, obj={"client_factory": lambda **kw: client})
    return result, client


def _deployed_url(client):
    call = client.stack.deploy.call_args
    return (call.kwargs if call else {}).get("template_url")


def test_publish_switches_govcloud_on_in_a_govcloud_region(tmp_path):
    result, client = _invoke(
        [
            "publish",
            "--source-dir",
            "{src}",
            "--region",
            GOV_REGION,
            "--bucket-basename",
            "lma-1",
        ],
        tmp_path,
    )
    assert result.exit_code == 0, result.output
    assert client.publish.publish.call_args.kwargs["govcloud"] is True
    # Rich wraps the long URL; compare without the line breaks.
    assert GOV_URL in result.output.replace("\n", "")


def test_publish_govcloud_flag_in_a_commercial_region(tmp_path):
    result, client = _invoke(
        [
            "publish",
            "--source-dir",
            "{src}",
            "--region",
            "us-west-2",
            "--bucket-basename",
            "lma-1",
            "--govcloud",
        ],
        tmp_path,
    )
    assert result.exit_code == 0, result.output
    assert client.publish.publish.call_args.kwargs["govcloud"] is True


def test_publish_is_commercial_by_default(tmp_path):
    result, client = _invoke(
        [
            "publish",
            "--source-dir",
            "{src}",
            "--region",
            "us-west-2",
            "--bucket-basename",
            "lma-1",
        ],
        tmp_path,
    )
    assert result.exit_code == 0, result.output
    assert client.publish.publish.call_args.kwargs["govcloud"] is False


@pytest.mark.parametrize("command", ["publish", "deploy"])
def test_us_gov_east_1_is_refused(tmp_path, command):
    args = (
        ["publish", "--source-dir", "{src}", "--bucket-basename", "lma-1"]
        if command == "publish"
        else ["deploy", "--from-code", "{src}", "--bucket-basename", "lma-1"]
    )
    result, client = _invoke(args + ["--region", "us-gov-east-1"], tmp_path)
    assert result.exit_code != 0
    assert "us-gov-west-1 only" in result.output
    client.publish.publish.assert_not_called()


def test_no_govcloud_is_refused_in_a_govcloud_region(tmp_path):
    result, client = _invoke(
        [
            "publish",
            "--source-dir",
            "{src}",
            "--region",
            GOV_REGION,
            "--bucket-basename",
            "lma-1",
            "--no-govcloud",
        ],
        tmp_path,
    )
    assert result.exit_code != 0
    client.publish.publish.assert_not_called()


def test_deploy_in_govcloud_deploys_the_govcloud_template(tmp_path):
    result, client = _invoke(
        [
            "deploy",
            "--from-code",
            "{src}",
            "--region",
            GOV_REGION,
            "--bucket-basename",
            "lma-1",
        ],
        tmp_path,
    )
    assert result.exit_code == 0, result.output
    assert client.publish.publish.call_args.kwargs["govcloud"] is True
    assert _deployed_url(client) == GOV_URL


def test_deploy_refuses_to_fall_back_to_the_commercial_template(tmp_path):
    result, client = _invoke(
        [
            "deploy",
            "--from-code",
            "{src}",
            "--region",
            GOV_REGION,
            "--bucket-basename",
            "lma-1",
        ],
        tmp_path,
        client=_client(govcloud_url=""),
    )
    assert result.exit_code != 0
    assert "Not deploying the commercial template" in result.output
    client.stack.deploy.assert_not_called()


def test_deploy_in_govcloud_needs_from_code(tmp_path):
    result, client = _invoke(["deploy", "--region", GOV_REGION], tmp_path)
    assert result.exit_code != 0
    assert "--from-code" in result.output
    client.stack.deploy.assert_not_called()


def test_deploy_in_govcloud_refuses_a_commercial_template_url(tmp_path):
    result, client = _invoke(
        ["deploy", "--region", GOV_REGION, "--template-url", COMMERCIAL_URL], tmp_path
    )
    assert result.exit_code != 0
    assert "not a GovCloud template" in result.output
    client.stack.deploy.assert_not_called()


def test_deploy_in_govcloud_accepts_a_govcloud_template_url(tmp_path):
    result, client = _invoke(
        ["deploy", "--region", GOV_REGION, "--template-url", GOV_URL], tmp_path
    )
    assert result.exit_code == 0, result.output
    assert _deployed_url(client) == GOV_URL


def test_commercial_deploy_from_code_is_unchanged(tmp_path):
    result, client = _invoke(
        [
            "deploy",
            "--from-code",
            "{src}",
            "--region",
            "us-west-2",
            "--bucket-basename",
            "lma-1",
        ],
        tmp_path,
    )
    assert result.exit_code == 0, result.output
    assert client.publish.publish.call_args.kwargs["govcloud"] is False
    assert _deployed_url(client) == COMMERCIAL_URL


def test_deploy_wait_in_govcloud_follows_an_operation_in_progress(tmp_path):
    client = _client()
    client.stack.check_in_progress.return_value = MagicMock(
        operation="UPDATE", status="UPDATE_IN_PROGRESS"
    )
    client.stack.monitor.return_value = MagicMock(success=True, outputs={})
    result, client = _invoke(
        ["deploy", "--region", GOV_REGION, "--stack-name", "LMA", "--wait"],
        tmp_path,
        client,
    )
    assert result.exit_code == 0, result.output
    client.stack.monitor.assert_called_once()
    client.stack.deploy.assert_not_called()


def test_deploy_govcloud_in_a_commercial_region_is_refused_before_building(tmp_path):
    result, client = _invoke(
        [
            "deploy",
            "--from-code",
            "{src}",
            "--region",
            "us-west-2",
            "--bucket-basename",
            "lma-1",
            "--govcloud",
        ],
        tmp_path,
    )
    assert result.exit_code != 0
    assert "us-gov-west-1 only" in result.output
    client.publish.publish.assert_not_called()
