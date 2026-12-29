# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The publish paths that build what a stack used to build while it deployed.

The desktop app's per-platform source zips, and the transcriber and Virtual
Participant templates stamped with their image digests and the image bootstrap,
are checked over the real stack directories and templates. Docker is not run:
the image build is replaced with a fixed result, which ``test_images.py`` covers.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from lma_sdk._core import publish as publish_module
from lma_sdk._core.publish import STACK_DEFINITIONS, Publisher
from lma_sdk.exceptions import LMAPublishError

REPO = Path(__file__).resolve().parents[3]
DIGESTS = {
    "websocket-transcriber": "sha256:" + "a" * 64,
    "virtual-participant": "sha256:" + "b" * 64,
}


def _loader() -> type:
    loader = type("CfnLoader", (yaml.SafeLoader,), {})

    def construct(_loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return {suffix: _loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {suffix: _loader.construct_sequence(node, deep=True)}
        return {suffix: _loader.construct_mapping(node, deep=True)}

    loader.add_multi_constructor("!", construct)
    return loader


def _parse(text: str) -> dict:
    return yaml.load(text, Loader=_loader())  # noqa: S506 - SafeLoader subclass


def _stack(name: str):
    return next(s for s in STACK_DEFINITIONS if s.name == name)


class Recorder:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}

    def upload_file(self, path, bucket, key, **_kw):
        self.uploads[key] = Path(path).read_bytes()


def _fake_images(stack_name: str) -> dict:
    keys = [key for key, _, _ in publish_module.CONTAINER_IMAGES.get(stack_name, ())]
    from lma_sdk._core.image_bootstrap import inline

    return {
        "digests": {key: DIGESTS[key] for key in keys},
        "tokens": {
            inline.PLACEHOLDER: inline.yaml_scalar(inline.build_inline_code(REPO)),
            "<IMAGES_SOURCE_BUCKET_TOKEN>": "bucket-us-east-1",
            "<IMAGES_READ_PREFIX_TOKEN>": "prefix",
            "<IMAGES_MANIFEST_KEY_TOKEN>": "prefix/9.9.9/images/manifests/sha256-" + "c" * 64 + ".json",
            "<IMAGES_MANIFEST_SHA256_TOKEN>": "c" * 64,
            **(
                {
                    publish_module.DEPLOY_TIME_COMPONENTS_TOKEN: publish_module.deploy_time_components_scalar(
                        REPO / stack_name / "deploy-time-components.json", "virtual-participant"
                    )
                }
                if "virtual-participant" in keys
                else {}
            ),
        },
    }


def _publish(client, tmp_path: Path, stack_name: str, method: str) -> tuple[dict, Recorder]:
    recorder = Recorder()
    publisher = Publisher(client)
    with patch.object(Publisher, "_s3", new=recorder), patch.object(
        Publisher, "_validate_template"
    ), patch.object(
        Publisher, "_publish_container_images", return_value=_fake_images(stack_name)
    ):
        result = getattr(publisher, method)(
            stack_def=_stack(stack_name),
            project_dir=REPO,
            bucket="bucket-us-east-1",
            prefix_and_version="prefix/9.9.9",
            region="us-east-1",
            version="9.9.9",
            tmpdir=tmp_path,
        )
    return result, recorder


class TestDesktopAppPackages:
    def test_one_zip_per_platform_without_the_deployment_config(self, client, tmp_path):
        result, recorder = _publish(
            client, tmp_path, "lma-desktop-capture-app-stack", "_publish_zip_app_src_with_token_replace"
        )
        mac = zipfile.ZipFile(io.BytesIO(recorder.uploads[result["desktop_macos_package_s3_key"]]))
        win = zipfile.ZipFile(io.BytesIO(recorder.uploads[result["desktop_windows_package_s3_key"]]))
        assert "install-macos.sh" in mac.namelist()
        assert "README.md" in mac.namelist()
        assert "README.md" in win.namelist()
        for archive in (mac, win):
            assert "lma-config.json" not in archive.namelist()
            assert not any(n.startswith(("macos/", "windows/")) for n in archive.namelist())

    def test_install_script_keeps_its_execute_bit(self, client, tmp_path):
        result, recorder = _publish(
            client, tmp_path, "lma-desktop-capture-app-stack", "_publish_zip_app_src_with_token_replace"
        )
        mac = zipfile.ZipFile(io.BytesIO(recorder.uploads[result["desktop_macos_package_s3_key"]]))
        source_mode = (REPO / "lma-desktop-capture-app-stack/source/macos/install-macos.sh").stat().st_mode
        assert (mac.getinfo("install-macos.sh").external_attr >> 16) & 0o111 == source_mode & 0o111

    def test_template_is_stamped_and_names_both_downloads(self, client, tmp_path):
        _, recorder = _publish(
            client, tmp_path, "lma-desktop-capture-app-stack", "_publish_zip_app_src_with_token_replace"
        )
        text = recorder.uploads["prefix/9.9.9/lma-desktop-capture-app-stack/template.yaml"].decode()
        assert "_TOKEN>" not in text
        packages = _parse(text)["Resources"]["DesktopAppPackages"]["Properties"]["Packages"]
        assert packages[0]["TargetKey"] == "lma-desktop-capture-app-macos-v9.9.9.zip"
        assert "lma-desktop-capture-app-windows-v9.9.9.zip" in json.dumps(packages)


@pytest.mark.parametrize(
    "stack_name, method, template_key, image_key",
    [
        (
            "lma-websocket-transcriber-stack",
            "_publish_container_image_stack",
            "prefix/9.9.9/lma-websocket-transcriber-stack/9.9.9/template.yaml",
            "websocket-transcriber",
        ),
        (
            "lma-virtual-participant-stack",
            "_publish_zip_and_upload",
            "prefix/9.9.9/lma-virtual-participant-stack/template.yaml",
            "virtual-participant",
        ),
    ],
)
class TestImageStacks:
    def test_template_pins_the_digest_and_carries_the_bootstrap(
        self, client, tmp_path, stack_name, method, template_key, image_key
    ):
        _, recorder = _publish(client, tmp_path, stack_name, method)
        text = recorder.uploads[template_key].decode()

        assert not re.findall(r"<IMAGE_DIGEST:[^>]*>|<[A-Z0-9_]*_TOKEN>", text)
        assert f"@{DIGESTS[image_key]}" in text
        resources = _parse(text)["Resources"]
        bootstrap = resources["ImageBootstrap"]["Properties"]
        assert bootstrap["ManifestKey"].endswith("c" * 64 + ".json")
        assert bootstrap["ManifestSha256"] == "c" * 64
        assert bootstrap["SourceBucket"] == "bucket-us-east-1"
        code = resources["ImageBootstrapFunction"]["Properties"]["Code"]["ZipFile"]
        namespace: dict = {}
        exec(compile(code, "inline", "exec"), namespace)  # noqa: S102 - the template's own code
        assert callable(namespace["handler"])

    def test_bootstrap_may_read_only_the_image_layouts(
        self, client, tmp_path, stack_name, method, template_key, image_key
    ):
        _, recorder = _publish(client, tmp_path, stack_name, method)
        text = recorder.uploads[template_key].decode()
        assert "arn:${AWS::Partition}:s3:::bucket-us-east-1/prefix/*/images/*" in text


def test_vp_publish_uploads_no_container_source_zip(client, tmp_path):
    result, recorder = _publish(client, tmp_path, "lma-virtual-participant-stack", "_publish_zip_and_upload")
    names = [key.rsplit("/", 1)[-1] for key in recorder.uploads]
    assert not any(name.startswith("src-") for name in names)
    assert result["vp_microvm_src_s3_location"].startswith("bucket-us-east-1/prefix/9.9.9/")
    assert result["vp_launcher_s3_key"]


def test_stamping_refuses_an_image_the_template_does_not_name():
    images = _fake_images("lma-websocket-transcriber-stack")
    images["digests"]["stray"] = DIGESTS["virtual-participant"]
    text = (REPO / "lma-websocket-transcriber-stack/deployment/lma-websocket-transcriber.yaml").read_text()
    with pytest.raises(LMAPublishError, match="stray"):
        Publisher._stamp_images(text, images, "transcriber")


def test_stamping_refuses_a_template_left_with_a_token():
    images = _fake_images("lma-websocket-transcriber-stack")
    del images["tokens"]["<IMAGES_MANIFEST_SHA256_TOKEN>"]
    text = (REPO / "lma-websocket-transcriber-stack/deployment/lma-websocket-transcriber.yaml").read_text()
    with pytest.raises(LMAPublishError, match="IMAGES_MANIFEST_SHA256_TOKEN"):
        Publisher._stamp_images(text, images, "transcriber")


def test_container_image_build_inputs(client, tmp_path):
    """The specs handed to the image build: contexts, platforms and keys."""
    publisher = Publisher(client)
    captured = {}

    def fake_build(specs, layout_dir, **kwargs):
        captured["specs"] = list(specs)
        captured["layout_dir"] = layout_dir
        captured["no_cache"] = kwargs.get("no_cache")
        raise publish_module.image_build.ImageBuildError("stop here")

    with patch.object(publish_module.image_build, "build_images", side_effect=fake_build), patch.object(
        Publisher, "_image_tar_builder", return_value=None
    ), pytest.raises(LMAPublishError, match="stop here"):
        publisher._publish_container_images(
            stack_def=_stack("lma-virtual-participant-stack"),
            project_dir=REPO,
            bucket="b",
            prefix_and_version="p/1",
            force=True,
        )
    (spec,) = captured["specs"]
    assert spec.key == "virtual-participant"
    assert spec.platform == "linux/amd64"
    assert spec.context == REPO / "lma-virtual-participant-stack/backend"
    assert spec.build_args["BUILD_SOURCE"] == "publish"
    # The published image leaves out the components the bootstrap adds at deployment.
    assert spec.build_args["LMA_DEPLOY_TIME_COMPONENTS"] == "omit"
    assert "LMA_STALE_DEBIAN_PINS" not in spec.build_args
    assert captured["no_cache"] is True
    assert captured["layout_dir"] == REPO / ".lma-publish/images"


def test_the_stale_debian_pins_setting_is_passed_to_the_vp_build(client, monkeypatch):
    monkeypatch.setenv("LMA_STALE_DEBIAN_PINS", "warn")
    captured = {}

    def fake_build(specs, layout_dir, **kwargs):
        captured["specs"] = list(specs)
        raise publish_module.image_build.ImageBuildError("stop here")

    with patch.object(publish_module.image_build, "build_images", side_effect=fake_build), patch.object(
        Publisher, "_image_tar_builder", return_value=None
    ), pytest.raises(LMAPublishError, match="stop here"):
        Publisher(client)._publish_container_images(
            stack_def=_stack("lma-virtual-participant-stack"),
            project_dir=REPO,
            bucket="b",
            prefix_and_version="p/1",
            force=True,
        )
    assert captured["specs"][0].build_args["LMA_STALE_DEBIAN_PINS"] == "warn"


class TestDeployTimeComponents:
    """The VP template carries the components spec the bootstrap reads."""

    SPEC = REPO / "lma-virtual-participant-stack" / "deploy-time-components.json"

    def test_the_spec_is_stamped_as_json_text_without_its_description(self):
        import json

        import yaml

        text = yaml.safe_load("Components: " + publish_module.deploy_time_components_scalar(
            self.SPEC, "virtual-participant"))["Components"]
        spec = json.loads(text)
        assert spec["image"] == "virtual-participant" and "description" not in spec
        assert spec["components"] == json.loads(self.SPEC.read_text())["components"]

    def test_a_malformed_pin_stops_the_publish(self, tmp_path):
        import json

        spec = json.loads(self.SPEC.read_text())
        next(c for c in spec["components"] if c["name"].startswith("@zoom/"))["sha256"] = "not-a-hash"
        bad = tmp_path / "spec.json"
        bad.write_text(json.dumps(spec))
        with pytest.raises(LMAPublishError, match="sha256"):
            publish_module.deploy_time_components_scalar(bad, "virtual-participant")

    def test_every_architecture_the_spec_names_is_checked(self, tmp_path):
        import json

        spec = json.loads(self.SPEC.read_text())
        browser = next(c for c in spec["components"] if c["name"] == "CloakBrowser Chromium")
        browser["architectures"]["arm64"]["url"] = "https://example.com/x.tar.gz"
        bad = tmp_path / "spec.json"
        bad.write_text(json.dumps(spec))
        with pytest.raises(LMAPublishError, match="not https on one of"):
            publish_module.deploy_time_components_scalar(bad, "virtual-participant")

    def test_a_malformed_debian_pin_of_either_architecture_stops_the_publish(self, tmp_path):
        import json

        spec = json.loads(self.SPEC.read_text())
        debian = next(c for c in spec["components"] if c.get("kind") == "debian")
        debian["architectures"]["arm64"]["packages"][0]["size"] = 0
        bad = tmp_path / "spec.json"
        bad.write_text(json.dumps(spec))
        with pytest.raises(LMAPublishError, match="is not a byte count"):
            publish_module.deploy_time_components_scalar(bad, "virtual-participant")
