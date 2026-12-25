# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Packaging the MCP servers layer when no server installed a package.

The MCP layer build (``MCPLayerBuildProject``) zips ``layer/`` and publishes it.
Lambda refuses to publish a zip without a file in it ("Uploaded file must be a
non-empty zip"), and with no package-based MCP server installed, which is every
new stack, the layer holds only its empty ``python/`` directory. The packaging
commands are run here as the buildspec writes them, under ``bash`` with the real
``zip``, and the archive they make is read back.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened

FIRST = 'echo "Packaging Lambda layer"'


def _packaging_commands() -> list[str]:
    """From the packaging echo to the zip, as the buildspec lists them."""
    resources = flattened()["Resources"]
    spec = yaml.safe_load(resources["MCPLayerBuildProject"]["Properties"]["Source"]["BuildSpec"])
    commands = spec["phases"]["build"]["commands"]
    start = commands.index(FIRST)
    end = next(i for i in range(start, len(commands)) if "zip -r ../mcp-layer.zip" in commands[i])
    return commands[start : end + 1]


def _package(tmp_path: Path, files: dict[str, str]) -> zipfile.ZipFile:
    if shutil.which("zip") is None:
        if os.environ.get("CI"):
            pytest.fail("zip is not installed; CI must install it to run the buildspec step")
        pytest.skip("zip is not installed")
    (tmp_path / "layer" / "python").mkdir(parents=True)
    for name, text in files.items():
        path = tmp_path / "layer" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    script = "set -e\n" + "\n".join(_packaging_commands())
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return zipfile.ZipFile(tmp_path / "mcp-layer.zip")


def _files(archive: zipfile.ZipFile) -> list[str]:
    return [info.filename for info in archive.infolist() if not info.is_dir()]


def test_a_layer_without_packages_is_zipped_with_a_file_in_it(tmp_path: Path) -> None:
    files = _files(_package(tmp_path, {}))
    assert files, "the zip holds no file, which Lambda refuses to publish"
    # The note is at the layer's root (/opt), not on the import path (/opt/python).
    assert files == ["mcp-servers-layer.txt"]


def test_a_layer_with_packages_holds_only_them(tmp_path: Path) -> None:
    files = _files(_package(tmp_path, {"python/some_server/__init__.py": "VALUE = 1\n"}))
    assert files == ["python/some_server/__init__.py"]
