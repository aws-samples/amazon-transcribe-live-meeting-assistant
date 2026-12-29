# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The components the Virtual Participant image is published without.

deploy-time-components.json pins what the stack's ImageBootstrap downloads and adds
at deployment. These tests hold it to the lockfile, the cloakbrowser wrapper, the
Dockerfile that leaves the same files out, and the template that passes it on.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

STACK = Path(__file__).resolve().parents[1]
SPEC = json.loads((STACK / "deploy-time-components.json").read_text())
LOCK = json.loads((STACK / "backend" / "package-lock.json").read_text())["packages"]
DOCKERFILE = (STACK / "backend" / "Dockerfile").read_text()
TEMPLATE = (STACK / "template.yaml").read_text()
BROWSER = next(c for c in SPEC["components"] if "architectures" in c and c.get("kind") != "debian")


def _size(component: dict, arch: dict) -> int:
    if component.get("kind") == "debian":
        return sum(p["size"] for p in arch["packages"])
    return arch["size"]


def test_each_npm_component_is_the_package_the_lockfile_installs() -> None:
    names = set()
    for component in (c for c in SPEC["components"] if "architectures" not in c):
        name = component["path"].split("node_modules/", 1)[1]
        locked = LOCK[f"node_modules/{name}"]
        assert component["url"] == locked["resolved"], name
        assert component["integrity"] == locked["integrity"], name
        assert component["name"] == f"{name} {locked['version']}"
        assert component["path"] == f"srv/node_modules/{name}" and component["strip"] == "package/"
        names.add(name)
    assert names == {"@zoom/meetingsdk", "@azure/communication-calling", "@azure/communication-calling-effects"}


def test_the_browser_build_is_the_one_the_wrapper_launches() -> None:
    """The npm cloakbrowser wrapper resolves <cache>/chromium-<version>/chrome."""
    config = STACK / "backend" / "node_modules" / "cloakbrowser" / "dist" / "config.js"
    if not config.is_file():
        pytest.skip("backend/node_modules is not installed")
    text = config.read_text()
    for arch, tag in (("amd64", "linux-x64"), ("arm64", "linux-arm64")):
        version = re.search(rf'"{tag}": "([0-9.]+)"', text).group(1)
        entry = BROWSER["architectures"][arch]
        assert entry["path"] == f"opt/cloakbrowser/chromium-{version}", arch
        assert entry["url"] == (
            "https://github.com/CloakHQ/cloakbrowser/releases/download/"
            f"chromium-v{version}/cloakbrowser-{tag}.tar.gz"
        )
    assert BROWSER["executables"] == ["chrome"]


def test_the_dockerfile_leaves_out_exactly_what_the_bootstrap_adds() -> None:
    assert "ARG LMA_DEPLOY_TIME_COMPONENTS=install" in DOCKERFILE
    assert "CLOAKBROWSER_CACHE_DIR=/opt/cloakbrowser" in DOCKERFILE
    removed = set(re.findall(r"node_modules/(@[\w.-]+/[\w.-]+)", DOCKERFILE.split("= omit ]", 1)[1]))
    npm = {c["path"].split("node_modules/", 1)[1] for c in SPEC["components"] if "architectures" not in c}
    assert removed == npm
    # The browser is installed only when the build installs the components.
    install = DOCKERFILE.split('if [ "${LMA_DEPLOY_TIME_COMPONENTS}" = install ]; then', 1)[1]
    assert install.lstrip(" \\\n").startswith("python -m cloakbrowser install")


def test_the_owner_is_the_user_the_image_runs_as() -> None:
    assert SPEC["owner"] == {"uid": 1000, "gid": 1000, "user": "appuser", "group": "appuser"}
    assert "useradd -m -d /home/appuser" in DOCKERFILE and "USER appuser" in DOCKERFILE


def test_the_template_passes_the_spec_and_room_for_it() -> None:
    assert "Components: <DEPLOY_TIME_COMPONENTS_TOKEN>" in TEMPLATE
    assert "PublishedImageDigest: <IMAGE_DIGEST:virtual-participant>" in TEMPLATE
    function = TEMPLATE.split("  ImageBootstrapFunction:\n", 1)[1].split("\n  ImageBootstrap:\n", 1)[0]
    size = int(re.search(r"EphemeralStorage:\s+Size: (\d+)", function).group(1))
    downloads = sum(
        max([c.get("size", 0)] + [_size(c, a) for a in (c.get("architectures") or {}).values()])
        for c in SPEC["components"]
    )
    # components.SPACE_FACTOR (3) times the downloads, plus the 512 MB the runtime uses.
    assert size * 1024 * 1024 >= 3 * downloads + 512 * 1024 * 1024
    assert "${ImageBootstrap.ImageDigest}" in TEMPLATE.split("docker pull", 1)[1].split("\n", 1)[0]
