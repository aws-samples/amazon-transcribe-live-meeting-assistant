# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The GovCloud step of the publish: the lint gate, the S3 walk and the upload.

cfn-lint is not run here (the subprocess is replaced), and S3 is an in-memory
fake, so the tests need neither cfn-lint nor credentials.
"""

from __future__ import annotations

import io
import subprocess

import pytest

from lma_sdk._core import publish as core_publish
from lma_sdk._core.govcloud import cfn_yaml
from lma_sdk._core.govcloud import publish as gov
from lma_sdk.exceptions import LMAValidationError

BUCKET = "lma-1-us-west-2"
REGION = "us-west-2"
PREFIX = "lma"
PV = "lma/0.4.3"


# ──────────────────────────────────────────────────────────────
# The lint gate
# ──────────────────────────────────────────────────────────────


def _runner(stdout="", returncode=0, stderr=""):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    run.calls = calls
    return run


@pytest.fixture(name="cfn_lint_installed")
def cfn_lint_installed_fixture(monkeypatch):
    monkeypatch.setattr(gov.shutil, "which", lambda name: "/usr/bin/cfn-lint")


def test_lint_region_is_us_gov_west_1():
    assert gov.LINT_REGION == "us-gov-west-1"


def test_the_files_come_before_the_region(cfn_lint_installed):
    # With --region first, cfn-lint reads the file names as more Regions and
    # lints nothing (IDP's false pass).
    run = _runner()
    gov.lint_templates(["/w/a.yaml", "/w/b.yaml"], run=run)
    cmd = run.calls[0]
    assert cmd[:3] == ["cfn-lint", "/w/a.yaml", "/w/b.yaml"]
    assert cmd[cmd.index("--region") + 1] == "us-gov-west-1"


def test_errors_fail_and_warnings_do_not(cfn_lint_installed):
    output = (
        "/w/a.yaml:10:3:10:20:E3006:Resource type 'AWS::CloudFront::Distribution' does not exist in 'us-gov-west-1'\n"
        "/w/a.yaml:12:3:12:20:W3005:dependency already enforced\n"
        "/w/b.yaml:1:1:1:2:I3042:informational\n"
    )
    result = gov.lint_templates(["/w/a.yaml"], run=_runner(output, returncode=14))
    assert len(result.errors) == 1 and "E3006" in result.errors[0]
    assert result.warnings == 1
    clean = gov.lint_templates(
        ["/w/a.yaml"], run=_runner("/w/a.yaml:1:1:1:2:W3005:x\n", returncode=4)
    )
    assert clean.errors == []


def test_cfn_lint_failing_without_findings_fails_the_gate(cfn_lint_installed):
    result = gov.lint_templates(
        ["/w/a.yaml"], run=_runner("", returncode=1, stderr="Traceback")
    )
    assert result.errors


def test_a_missing_cfn_lint_fails_rather_than_skipping(monkeypatch):
    monkeypatch.setattr(gov.shutil, "which", lambda name: None)
    with pytest.raises(gov.GovCloudPublishError, match="pip install cfn-lint"):
        gov.lint_templates(["/w/a.yaml"])


# ──────────────────────────────────────────────────────────────
# Template URLs and keys
# ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        f"https://s3.{REGION}.amazonaws.com/{BUCKET}/{PV}/x/template.yaml",
        f"https://{BUCKET}.s3.{REGION}.amazonaws.com/{PV}/x/template.yaml",
        f"https://s3-{REGION}.amazonaws.com/{BUCKET}/{PV}/x/template.yaml",
    ],
)
def test_template_urls_of_either_style_are_read(url):
    assert gov.parse_template_url(url) == (BUCKET, f"{PV}/x/template.yaml")


def test_govcloud_copies_sit_beside_the_commercial_ones():
    assert (
        gov.govcloud_key(f"{PREFIX}/lma-main.yaml", PREFIX, PV)
        == "lma/lma-main-govcloud.yaml"
    )
    assert gov.govcloud_key(f"{PV}/lma-vpc-stack/template.yaml", PREFIX, PV) == (
        "lma/0.4.3/govcloud/lma-vpc-stack/template.yaml"
    )
    with pytest.raises(gov.GovCloudPublishError, match="outside"):
        gov.govcloud_key("other/x.yaml", PREFIX, PV)


# ──────────────────────────────────────────────────────────────
# The S3 walk
# ──────────────────────────────────────────────────────────────


class FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.uploads = []

    def get_object(self, Bucket, Key):  # noqa: N803 - boto3's names
        assert Bucket == BUCKET
        return {"Body": io.BytesIO(self.objects[Key].encode())}

    def upload_file(self, path, bucket, key):
        assert bucket == BUCKET
        with open(path, encoding="utf-8") as handle:
            self.objects[key] = handle.read()
        self.uploads.append(key)


VPC_TEMPLATE = """
Resources:
  Vpc:
    Type: AWS::EC2::VPC
    Properties:
      CidrBlock: 10.0.0.0/16
Outputs:
  VpcId:
    Value: !Ref Vpc
"""


def _main_template(child_url):
    return f"""
Resources:
  VPCSTACK:
    Type: AWS::CloudFormation::Stack
    Properties:
      TemplateURL: {child_url}
Outputs:
  Vpc:
    Value: !GetAtt VPCSTACK.Outputs.VpcId
"""


@pytest.fixture(name="minimal_rules")
def minimal_rules_fixture(monkeypatch):
    """The walk with a two-template tree, transformed by the common changes only."""
    from lma_sdk._core.govcloud import rules

    monkeypatch.setitem(rules.RULES, "main", rules._no_changes)  # noqa: SLF001


def test_publish_transforms_lints_and_uploads_the_tree(tmp_path, minimal_rules):
    child_key = f"{PV}/lma-vpc-stack/template.yaml"
    s3 = FakeS3(
        {
            "lma/lma-main.yaml": _main_template(
                f"https://s3.{REGION}.amazonaws.com/{BUCKET}/{child_key}"
            ),
            child_key: VPC_TEMPLATE,
        }
    )
    linted = []

    def lint(paths):
        linted.extend(paths)
        return gov.LintResult([], 2)

    validated = []
    result = gov.publish_govcloud(
        s3=s3,
        bucket=BUCKET,
        region=REGION,
        prefix=PREFIX,
        prefix_and_version=PV,
        lint=lint,
        validate=validated.append,
        workdir=str(tmp_path),
    )
    gov_child = f"{PV}/govcloud/lma-vpc-stack/template.yaml"
    assert result.template_key == "lma/lma-main-govcloud.yaml"
    assert (
        result.template_url
        == f"https://s3.{REGION}.amazonaws.com/{BUCKET}/lma/lma-main-govcloud.yaml"
    )
    assert validated == [result.template_url]
    assert len(linted) == 2
    # The child is uploaded before the parent that names it.
    assert s3.uploads == [gov_child, "lma/lma-main-govcloud.yaml"]
    main = cfn_yaml.loads(s3.objects["lma/lma-main-govcloud.yaml"])
    assert main["Resources"]["VPCSTACK"]["Properties"]["TemplateURL"] == (
        f"https://s3.{REGION}.amazonaws.com/{BUCKET}/{gov_child}"
    )
    assert main["Metadata"]["LmaGovCloud"] == {"Region": "us-gov-west-1"}
    # The commercial templates are left as they were.
    assert cfn_yaml.loads(s3.objects["lma/lma-main.yaml"])["Resources"]["VPCSTACK"][
        "Properties"
    ]["TemplateURL"].endswith(child_key)
    assert "removed resources" not in "\n".join(result.summary_lines())


def test_a_lint_error_uploads_nothing(tmp_path, minimal_rules):
    child_key = f"{PV}/lma-vpc-stack/template.yaml"
    s3 = FakeS3(
        {
            "lma/lma-main.yaml": _main_template(
                f"https://s3.{REGION}.amazonaws.com/{BUCKET}/{child_key}"
            ),
            child_key: VPC_TEMPLATE,
        }
    )
    with pytest.raises(gov.GovCloudPublishError, match="E3006"):
        gov.publish_govcloud(
            s3=s3,
            bucket=BUCKET,
            region=REGION,
            prefix=PREFIX,
            prefix_and_version=PV,
            lint=lambda paths: gov.LintResult(["x.yaml:1:1:1:1:E3006:no such type"], 0),
            workdir=str(tmp_path),
        )
    assert s3.uploads == []


def test_a_nested_template_in_another_bucket_is_refused(tmp_path, minimal_rules):
    s3 = FakeS3(
        {
            "lma/lma-main.yaml": _main_template(
                f"https://s3.{REGION}.amazonaws.com/other/{PV}/x.yaml"
            )
        }
    )
    with pytest.raises(gov.GovCloudPublishError, match="not lma-1"):
        gov.publish_govcloud(
            s3=s3,
            bucket=BUCKET,
            region=REGION,
            prefix=PREFIX,
            prefix_and_version=PV,
            lint=lambda paths: gov.LintResult(),
            workdir=str(tmp_path),
        )


# ──────────────────────────────────────────────────────────────
# When the publish produces GovCloud templates
# ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("requested", "region", "expected"),
    [
        (False, "us-west-2", False),
        (True, "us-west-2", True),
        (False, "us-gov-west-1", True),
        (True, "us-gov-west-1", True),
    ],
)
def test_resolve_govcloud(requested, region, expected):
    assert core_publish.resolve_govcloud(requested, region) is expected


def test_us_gov_east_1_is_refused():
    with pytest.raises(LMAValidationError, match="us-gov-west-1 only"):
        core_publish.resolve_govcloud(True, "us-gov-east-1")


def test_a_commercial_publish_runs_no_govcloud_step(monkeypatch):
    """With --govcloud off nothing reads, transforms or writes a GovCloud template."""
    called = []
    monkeypatch.setattr(gov, "publish_govcloud", lambda **kw: called.append(kw))
    publisher = core_publish.Publisher.__new__(core_publish.Publisher)
    publisher._govcloud = False  # noqa: SLF001
    assert not called
    # The commercial template validation is not skipped either.
    validated = []
    publisher._client = None  # noqa: SLF001
    publisher._region = REGION  # noqa: SLF001
    publisher._validating_govcloud = False  # noqa: SLF001

    class Cfn:
        def validate_template(self, TemplateURL):  # noqa: N803
            validated.append(TemplateURL)

    monkeypatch.setattr(core_publish.Publisher, "_cfn", property(lambda self: Cfn()))
    publisher._validate_template("https://x/lma-main.yaml")  # noqa: SLF001
    assert validated == ["https://x/lma-main.yaml"]
    publisher._govcloud = True  # noqa: SLF001
    publisher._region = "us-gov-west-1"  # noqa: SLF001
    publisher._validate_template("https://x/lma-main.yaml")  # noqa: SLF001
    assert validated == ["https://x/lma-main.yaml"]


# ──────────────────────────────────────────────────────────────
# The whole publish, with and without --govcloud
# ──────────────────────────────────────────────────────────────


def _run_publish(tmp_path, monkeypatch, govcloud: bool, region: str = REGION, puts=None):
    from unittest.mock import MagicMock, patch

    from lma_sdk import LMAClient
    from lma_sdk.models.publish import PublishConfig

    from .test_publish_region import STACKS, _project

    validated, commands, envs, govcloud_calls = [], [], [], []

    def make_client(service, region_name=None, **_kw):
        svc = MagicMock()
        svc.validate_template.side_effect = lambda TemplateURL: validated.append(
            TemplateURL
        )
        if puts is not None:
            svc.put_object.side_effect = lambda **kw: puts.append((region_name, kw["Key"]))
        return svc

    session = MagicMock()
    session.region_name = region
    session.client.side_effect = make_client
    client = LMAClient(stack_name="LMA", session=session)

    def fake_run(cmd, cwd=None, env=None, **_kw):
        if cmd[0] == "git":
            return subprocess.CompletedProcess(
                cmd, 128, stdout="", stderr="not a git repository"
            )
        commands.append(cmd)
        envs.append(env or {})
        if "--output-template-file" in cmd:
            from pathlib import Path

            Path(cmd[cmd.index("--output-template-file") + 1]).write_text(
                (Path(cwd) / cmd[cmd.index("--template-file") + 1]).read_text()
            )
        if cmd[0] == "make" and "ui-bundle" in cmd:
            from pathlib import Path

            name = (
                "ui-feedfacefeedface.zip"
                if any(a.startswith("UI_BASE=") for a in cmd)
                else "ui-0123456789abcdef.zip"
            )
            bundle = Path(cwd) / "out" / name
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_bytes(b"PK")
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"UI_BUNDLE_FILE={bundle}\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_govcloud(self, bucket, region, prefix, prefix_and_version):
        govcloud_calls.append(self._govcloud_ui_bundle)  # noqa: SLF001
        return gov.GovCloudPublishResult(
            f"https://s3.{region}.amazonaws.com/{bucket}/{prefix}/lma-main-govcloud.yaml",
            f"{prefix}/lma-main-govcloud.yaml",
            MagicMock(summary_lines=lambda: ["x"]),
            gov.LintResult(),
            {},
        )

    monkeypatch.setattr(core_publish.Publisher, "_publish_govcloud", fake_govcloud)
    with (
        patch("lma_sdk._core.publish.check_prerequisites", return_value=[]),
        patch("lma_sdk._core.publish.subprocess.run", side_effect=fake_run),
        patch(
            "lma_sdk._core.publish.image_bootstrap_inline.build_inline_code",
            return_value="pass\n",
        ),
    ):
        result = core_publish.Publisher(client).publish(
            PublishConfig(
                bucket_basename="lma-1",
                prefix="lma",
                region=region,
                project_dir=str(_project(tmp_path)),
                stacks=STACKS,
                force=True,
                govcloud=govcloud,
            )
        )
    return result, validated, commands, envs, govcloud_calls


def test_a_commercial_publish_is_unchanged_by_the_govcloud_code(tmp_path, monkeypatch):
    result, validated, commands, envs, govcloud_calls = _run_publish(
        tmp_path, monkeypatch, False
    )
    assert result.success, [(r.stack_name, r.message) for r in result.stack_results]
    assert govcloud_calls == []
    assert result.govcloud_template_url == ""
    ui_builds = [c for c in commands if c[0] == "make"]
    assert ui_builds == [
        ["make", "--no-print-directory", "ui-bundle", "RELEASE_VERSION=1.2.3"]
    ]
    assert all("LMA_SKIP_TEMPLATE_VALIDATION" not in e for e in envs)
    assert result.template_url in validated


def test_a_govcloud_publish_builds_the_stage_path_ui_and_validates_only_the_govcloud_copy(
    tmp_path, monkeypatch
):
    result, validated, commands, envs, govcloud_calls = _run_publish(
        tmp_path, monkeypatch, False, region="us-gov-west-1"
    )
    assert result.success, [(r.stack_name, r.message) for r in result.stack_results]
    # On by default in a GovCloud Region.
    assert govcloud_calls == ["ui-feedfacefeedface.zip"]
    assert result.govcloud_template_url.endswith("/lma/lma-main-govcloud.yaml")
    assert "lma-main-govcloud.yaml" in result.console_url
    assert "console.amazonaws-us-gov.com" in result.console_url
    ui_builds = [c for c in commands if c[0] == "make"]
    assert [c[-1] for c in ui_builds] == ["RELEASE_VERSION=1.2.3", "UI_BASE=/prod/"]
    delegate = [e for c, e in zip(commands, envs) if c[0].endswith("publish.sh")]
    assert delegate and all(
        e.get("LMA_SKIP_TEMPLATE_VALIDATION") == "1" for e in delegate
    )
    # The commercial templates are not validated in GovCloud (the GovCloud copy is,
    # by the GovCloud step, which is faked here).
    assert validated == []


def test_a_govcloud_publish_in_a_commercial_region_still_validates_the_commercial_templates(
    tmp_path, monkeypatch
):
    result, validated, commands, envs, govcloud_calls = _run_publish(
        tmp_path, monkeypatch, True
    )
    assert result.success, [(r.stack_name, r.message) for r in result.stack_results]
    assert govcloud_calls == ["ui-feedfacefeedface.zip"]
    assert result.template_url in validated
    assert all("LMA_SKIP_TEMPLATE_VALIDATION" not in e for e in envs)


def test_a_govcloud_publish_carries_the_third_party_sources(tmp_path, monkeypatch):
    puts = []
    result, *_ = _run_publish(tmp_path, monkeypatch, False, region="us-gov-west-1", puts=puts)
    assert result.success, [(r.stack_name, r.message) for r in result.stack_results]
    assert ("us-gov-west-1", "lma/1.2.3/sources/SOURCES-MANIFEST.json") in puts
    assert [r.stack_name for r in result.stack_results if r.stack_name == "sources"] == ["sources"]
