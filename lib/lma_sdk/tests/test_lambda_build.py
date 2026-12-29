# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Publish-time builds of the AI stack's Python Lambda functions (no Docker, no AWS)."""

import hashlib
import io
import json
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import pytest
from lma_sdk._core import images, lambda_build, lambda_tree
from lma_sdk._core import publish as publish_module

from tests.image_fakes import sha

REPO_ROOT = Path(__file__).resolve().parents[3]
AI_DEPLOYMENT = REPO_ROOT / "lma-ai-stack" / "deployment"
#: The checked-in licence files the Lambda images carry (third-party-sources.json).
LICENCE_COPIES = Path("lib", "lma_sdk", "lma_sdk", "_core", "lambda_notices")

TEMPLATE = """\
Transform: AWS::Serverless-2016-10-31
Resources:
  ImageFunction:
    Type: AWS::Serverless::Function
    Metadata:
      LmaImage:
        Source: ../source/lambda_functions/alpha
        Layers:
          - shared_layer
    Properties:
      Architectures:
        - arm64
      PackageType: Image
      ImageUri: !Sub "${Repo}@<IMAGE_DIGEST:alpha.arm64>"
      ImageConfig:
        Command:
          - index.handler
  SecondHandler:
    Type: AWS::Serverless::Function
    Metadata:
      LmaImage:
        Source: ../source/lambda_functions/alpha
        Layers:
          - shared_layer
    Properties:
      Architectures:
        - arm64
      PackageType: Image
      ImageUri: !Sub "${Repo}@<IMAGE_DIGEST:alpha.arm64>"
      ImageConfig:
        Command:
          - other.handler
  ZipFunction:
    Type: AWS::Serverless::Function
    Metadata:
      LmaZip:
        Layers:
          - shared_layer
    Properties:
      Runtime: python3.12
      Handler: index.handler
      CodeUri: ../source/lambda_functions/beta
  Inline:
    Type: AWS::Lambda::Function
    Properties:
      Runtime: python3.12
      Handler: index.handler
      Code:
        ZipFile: "def handler(e, c): pass"
"""


@pytest.fixture
def stack(tmp_path):
    root = tmp_path / "stack"
    # The checkout's licence notices, which every image carries.
    for name in lambda_build.NOTICE_FILES:
        (tmp_path / name).write_text(f"{name}\n")
    # ...and the spec its SOURCES.txt is rendered from.
    shutil.copyfile(REPO_ROOT / "third-party-sources.json", tmp_path / "third-party-sources.json")
    # ...and the licence files it has the images carry.
    shutil.copytree(REPO_ROOT / LICENCE_COPIES, tmp_path / LICENCE_COPIES)
    for name in ("alpha", "beta"):
        source = root / "source" / "lambda_functions" / name
        source.mkdir(parents=True)
        (source / "index.py").write_text("def handler(event, context):\n    return 1\n")
        (source / "test_index.py").write_text("def test_x():\n    pass\n")
    (root / "source" / "lambda_functions" / "alpha" / "other.py").write_text(
        "def handler(e, c):\n    pass\n"
    )
    (root / "source" / "lambda_functions" / "beta" / "requirements.txt").write_text("crhelper\n")
    layer = root / "source" / "lambda_layers" / "shared_layer" / "shared"
    layer.mkdir(parents=True)
    (layer / "__init__.py").write_text("VALUE = 1\n")
    (root / "deployment").mkdir()
    (root / "deployment" / "t.yaml").write_text(TEMPLATE)
    return root


def _discover(stack, text=None):
    if text is not None:
        (stack / "deployment" / "t.yaml").write_text(text)
    return lambda_build.discover(stack / "deployment", ["t.yaml"])


# ── reading the templates ────────────────────────────────────────────────


def test_discover_reads_images_and_zips_but_not_inline_code(stack):
    found = {p.logical_id: p for p in _discover(stack)}
    assert set(found) == {"ImageFunction", "SecondHandler", "ZipFunction"}
    image = found["ImageFunction"]
    assert (image.kind, image.architecture, image.layers, image.image_key) == (
        "image",
        "arm64",
        ("shared_layer",),
        "alpha.arm64",
    )
    assert found["SecondHandler"].handler == "other.handler"
    assert (found["ZipFunction"].kind, found["ZipFunction"].architecture) == ("zip", "x86_64")
    assert found["ZipFunction"].layers == ("shared_layer",)


def test_an_image_uri_that_names_another_image_is_refused(stack):
    with pytest.raises(
        lambda_build.LambdaBuildError, match="ImageUri must name <IMAGE_DIGEST:alpha.arm64>"
    ):
        _discover(
            stack,
            TEMPLATE.replace(
                '@<IMAGE_DIGEST:alpha.arm64>"\n      ImageConfig:\n        Command:\n          - index',
                '@<IMAGE_DIGEST:alpha.x86_64>"\n      ImageConfig:\n        Command:\n          - index',
                1,
            ),
        )


def test_a_function_that_still_names_a_layer_resource_is_refused(stack):
    text = TEMPLATE.replace(
        "      CodeUri: ../source/lambda_functions/beta\n",
        "      CodeUri: ../source/lambda_functions/beta\n      Layers:\n        - !Ref SomeLayer\n",
    )
    with pytest.raises(lambda_build.LambdaBuildError, match="Layers is not supported"):
        _discover(stack, text)


def test_two_functions_of_one_image_must_agree_on_its_layers(stack):
    text = TEMPLATE.replace(
        '    Metadata:\n      LmaImage:\n        Source: ../source/lambda_functions/alpha\n        Layers:\n          - shared_layer\n    Properties:\n      Architectures:\n        - arm64\n      PackageType: Image\n      ImageUri: !Sub "${Repo}@<IMAGE_DIGEST:alpha.arm64>"\n      ImageConfig:\n        Command:\n          - other',
        '    Metadata:\n      LmaImage:\n        Source: ../source/lambda_functions/alpha\n    Properties:\n      Architectures:\n        - arm64\n      PackageType: Image\n      ImageUri: !Sub "${Repo}@<IMAGE_DIGEST:alpha.arm64>"\n      ImageConfig:\n        Command:\n          - other',
    )
    with pytest.raises(lambda_build.LambdaBuildError, match="share the image alpha.arm64"):
        _discover(stack, text)


def test_an_image_function_needs_its_handler_command(stack):
    text = TEMPLATE.replace(
        "      ImageConfig:\n        Command:\n          - index.handler\n", "", 1
    )
    with pytest.raises(lambda_build.LambdaBuildError, match="ImageConfig.Command"):
        _discover(stack, text)


def test_the_ai_stack_templates_are_all_buildable():
    """Every Python function of the AI stack is one lma publish can build."""
    found = lambda_build.discover(AI_DEPLOYMENT)
    assert {p.kind for p in found} == {"image", "zip"}
    for package in found:
        assert package.source.is_dir(), package
        for layer in package.layers:
            assert (REPO_ROOT / "lma-ai-stack" / "source" / "lambda_layers" / layer).is_dir()


# ── the generated Dockerfiles ──────────────────────────────────────────────


def test_the_image_dockerfile_copies_the_layers_in_order_then_the_function():
    text = lambda_build.image_dockerfile(["first_layer", "second_layer"])
    final = text.split("\nFROM public.ecr.aws/lambda/python:3.12\n", 1)[1]
    assert final.splitlines() == [
        "COPY notices/ /usr/share/doc/lma/",
        "COPY --from=layer_first_layer /out/ /opt/python/",
        "COPY --from=layer_second_layer /out/ /opt/python/",
        "COPY --from=function /out/ /var/task/",
    ]
    # Everything that runs code runs on the build host's own platform, so an arm64
    # image is built without emulation; the final stage only copies.
    stages = [line for line in text.splitlines() if line.startswith("FROM ")]
    assert stages[:3] == [
        "FROM --platform=$BUILDPLATFORM public.ecr.aws/lambda/python:3.12 AS layer_first_layer",
        "FROM --platform=$BUILDPLATFORM public.ecr.aws/lambda/python:3.12 AS layer_second_layer",
        "FROM --platform=$BUILDPLATFORM public.ecr.aws/lambda/python:3.12 AS function",
    ]
    assert "COPY layers/first_layer/ /src/" in text and "COPY function/ /src/" in text
    assert "lambda_tree.py /src /out /opt/python" in text
    assert "lambda_tree.py /src /out /var/task" in text
    assert "--only-binary=:all:" in text and "--python-version 3.12" in text


def test_a_zip_is_built_as_an_image_of_its_files_compiled_for_var_task():
    text = lambda_build.zip_dockerfile(["shared_layer"])
    assert text.rstrip().splitlines()[-3:] == [
        "FROM scratch",
        "COPY --from=layer_shared_layer /out/ /",
        "COPY --from=function /out/ /",
    ]
    assert "/opt/python" not in text


def test_the_base_image_lookup_sees_every_registry_image_once():
    refs = images.parse_base_images(lambda_build.image_dockerfile(["a", "b"]))
    assert refs == ["public.ecr.aws/lambda/python:3.12"]
    assert images.parse_base_images(lambda_build.zip_dockerfile(["a"])) == [
        "public.ecr.aws/lambda/python:3.12"
    ]


def test_the_pip_platforms_match_each_architecture():
    assert lambda_build.PIP_PLATFORMS["arm64"].split() == [
        "manylinux_2_34_aarch64",
        "manylinux_2_28_aarch64",
        "manylinux2014_aarch64",
    ]
    assert all(p.endswith("x86_64") for p in lambda_build.PIP_PLATFORMS["x86_64"].split())


# ── the tree script ────────────────────────────────────────────────────────


def test_the_tree_leaves_out_tests_and_compiles_every_module(tmp_path):
    source = tmp_path / "src"
    (source / "pkg" / "__pycache__").mkdir(parents=True)
    (source / "tests").mkdir()
    (source / "index.py").write_text("import pkg\n")
    (source / "pkg" / "__init__.py").write_text("X = 1\n")
    (source / "pkg" / "__pycache__" / "stale.cpython-312.pyc").write_bytes(b"old")
    (source / "pkg" / "data.json").write_text("{}")
    (source / "test_index.py").write_text("")
    (source / "conftest.py").write_text("")
    (source / "requirements.txt").write_text("x\n")
    (source / "tests" / "helper.py").write_text("")
    out = tmp_path / "out"
    assert lambda_tree.main(str(source), str(out), "/var/task") == 0
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    tag = sys.implementation.cache_tag
    assert files == [
        f"__pycache__/index.{tag}.pyc",
        "index.py",
        "pkg/__init__.py",
        f"pkg/__pycache__/__init__.{tag}.pyc",
        "pkg/data.json",
    ]
    pyc = (out / "pkg" / "__pycache__" / f"__init__.{tag}.pyc").read_bytes()
    # PEP 552 flags: hash-based (bit 0) and unchecked (bit 1 clear).
    assert int.from_bytes(pyc[4:8], "little") == 0b01
    assert all(oct(p.stat().st_mode)[-3:] in ("644", "755") for p in out.rglob("*"))


def test_the_tree_records_the_deployed_path_and_compiles_the_same_bytes_twice(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "mod.py").write_text("VALUES = frozenset({'a', 'b'})\n")
    outputs = []
    for run in ("one", "two"):
        out = tmp_path / run
        lambda_tree.main(str(source), str(out), "/opt/python")
        outputs.append(next(out.rglob("*.pyc")).read_bytes())
    assert outputs[0] == outputs[1]
    assert b"/opt/python/mod.py" in outputs[0]


def test_an_installed_package_file_that_does_not_compile_is_only_reported(tmp_path, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "index.py").write_text("X = 1\n")
    out = tmp_path / "out"
    (out / "somepkg" / "templates").mkdir(parents=True)
    (out / "somepkg" / "templates" / "py2.py").write_text("print 'hello'\n")
    assert lambda_tree.main(str(source), str(out), "/var/task") == 0
    assert "somepkg/templates/py2.py does not compile" in capsys.readouterr().err


def test_a_module_that_does_not_compile_fails_the_tree(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "bad.py").write_text("def (:\n")
    assert lambda_tree.main(str(source), str(tmp_path / "out"), "/var/task") == 1


# ── the zips ───────────────────────────────────────────────────────────────


def test_a_zip_is_the_trees_over_each_other_with_fixed_times(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    (first / "shared").mkdir(parents=True)
    second.mkdir()
    (first / "shared" / "__init__.py").write_text("layer\n")
    (first / "index.py").write_text("from the layer\n")
    (second / "index.py").write_text("from the function\n")
    script = second / "run.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    body = lambda_build.zip_trees([first, second])
    assert body == lambda_build.zip_trees([first, second])
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert archive.namelist() == ["index.py", "run.sh", "shared/__init__.py"]
        assert archive.read("index.py") == b"from the function\n"
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}
        modes = {info.filename: info.external_attr >> 16 for info in archive.infolist()}
        assert modes["run.sh"] == 0o100755 and modes["index.py"] == 0o100644


# ── the builder, with docker faked ─────────────────────────────────────────

BASE_DIGEST = "sha256:" + "1" * 64


def _layer_blob(tree: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(tree.rglob("*")):
            archive.add(path, arcname=path.relative_to(tree).as_posix(), recursive=False)
    return buffer.getvalue()


class FakeDocker:
    """Answers buildx: assembles the context's trees as the Dockerfile's stages would,
    and writes them as a one-layer OCI image tarball."""

    def __init__(self):
        self.builds = []

    def __call__(self, argv):
        argv = list(argv)
        if argv[:3] != ["docker", "buildx", "build"]:
            return 0, ""
        self.builds.append(argv)
        context = Path(argv[-1])
        dockerfile = Path(argv[argv.index("--file") + 1]).read_text()
        dest = Path(argv[argv.index("--output") + 1].split("dest=", 1)[1].split(",", 1)[0])
        with tempfile.TemporaryDirectory() as scratch:
            tree = Path(scratch) / "tree"
            for line in dockerfile.splitlines():
                match = re.match(r"COPY (\S+)/ /src/", line)
                if match:
                    lambda_tree.main(str(context / match.group(1)), str(tree), "/x")
            if "COPY --from=function /out/ /python/" in dockerfile:
                # A layer: its tree goes under python/.
                placed = Path(scratch) / "placed"
                (placed / "python").parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(tree), str(placed / "python"))
                tree = placed
            blob = _layer_blob(tree)
        config = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
        manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": sha(config),
                    "size": len(config),
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "digest": sha(blob),
                        "size": len(blob),
                    }
                ],
            }
        ).encode()
        index = json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": sha(manifest),
                        "size": len(manifest),
                    }
                ],
            }
        ).encode()
        with tarfile.open(dest, "w") as archive:
            for name, data in [("index.json", index)] + [
                (f"blobs/sha256/{sha(b)[7:]}", b) for b in (config, manifest, blob)
            ]:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return 0, ""


def _builder(stack, tmp_path, docker):
    return lambda_build.Builder(
        stack,
        tmp_path / "work",
        runner=docker,
        log=lambda _l: None,
        workers=2,
        resolver=lambda _ref: BASE_DIGEST,
    )


def test_the_builder_builds_one_image_per_key_and_one_per_zip(stack, tmp_path):
    docker = FakeDocker()
    result = _builder(stack, tmp_path, docker).build(_discover(stack), tmp_path / "layout")
    assert list(result.images) == ["alpha.arm64"]
    assert result.images["alpha.arm64"]["baseImages"] == {
        "public.ecr.aws/lambda/python:3.12": BASE_DIGEST
    }
    platforms = sorted(b[b.index("--platform") + 1] for b in docker.builds)
    assert platforms == ["linux/amd64", "linux/arm64"]
    context = tmp_path / "work" / "contexts" / "alpha.arm64"
    assert (context / "function" / "index.py").is_file()
    assert (context / "layers" / "shared_layer" / "shared" / "__init__.py").is_file()
    assert (context / "lambda_tree.py").is_file()
    (zip_path,) = result.zips.values()
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
    assert "shared/__init__.py" in names and "index.py" in names and "test_index.py" not in names
    assert zip_path.name == f"beta-{hashlib.sha256(zip_path.read_bytes()).hexdigest()[:16]}.zip"


def test_a_second_build_of_the_same_sources_builds_nothing(stack, tmp_path):
    first = FakeDocker()
    _builder(stack, tmp_path, first).build(_discover(stack), tmp_path / "layout")
    second = FakeDocker()
    _builder(stack, tmp_path, second).build(_discover(stack), tmp_path / "layout")
    assert first.builds and second.builds == []


def test_a_layer_change_rebuilds_the_images_that_use_it(stack, tmp_path):
    (spec, *_rest) = _builder(stack, tmp_path, FakeDocker()).specs(_discover(stack))
    before = images.cache_key(spec)
    (stack / "source" / "lambda_layers" / "shared_layer" / "shared" / "__init__.py").write_text(
        "VALUE = 2\n"
    )
    (spec, *_rest) = _builder(stack, tmp_path, FakeDocker()).specs(_discover(stack))
    assert images.cache_key(spec) != before


def test_the_remote_image_builder_builds_them_when_given(stack, tmp_path):
    docker = FakeDocker()
    built = []

    def tar_builder(spec, tar_path, no_cache):
        built.append(spec.key)
        code, _out = docker(images.buildx_command(spec, tar_path, no_cache))
        assert code == 0

    builder = lambda_build.Builder(
        stack,
        tmp_path / "work",
        runner=lambda argv: (1, "no local docker"),
        log=lambda _l: None,
        tar_builder=tar_builder,
        resolver=lambda _ref: BASE_DIGEST,
    )
    result = builder.build(_discover(stack), tmp_path / "layout")
    assert sorted(built) == ["alpha.arm64", "zip.t.ZipFunction"]
    assert list(result.images) == ["alpha.arm64"] and len(result.zips) == 1


# ── the publish's template stamping ────────────────────────────────────────


def test_zip_locations_replace_only_the_named_functions_code_uri():
    text = (
        "Resources:\n  A:\n    Type: AWS::Serverless::Function\n    Properties:\n"
        "      CodeUri: ../source/a\n  B:\n    Type: AWS::Serverless::Function\n"
        "    Properties:\n      CodeUri: ../source/b\nOutputs: {}\n"
    )
    stamped = publish_module._with_zip_locations(text, "t.yaml", {"t.yaml:B": "s3://bucket/b.zip"})
    assert "CodeUri: ../source/a" in stamped and "CodeUri: s3://bucket/b.zip" in stamped
    with pytest.raises(publish_module.LMAPublishError):
        publish_module._with_zip_locations(text, "t.yaml", {"t.yaml:C": "s3://bucket/c.zip"})


def test_nested_templates_are_packaged_from_their_stamped_copies():
    text = "    Properties:\n      TemplateURL: ../deployment/lma-ai-lambda-images.yaml\n"
    assert publish_module._with_local_nested_templates(text) == (
        "    Properties:\n      TemplateURL: ./lma-ai-lambda-images.yaml\n"
    )


def test_the_release_values_set_the_bootstrap_defaults():
    text = (
        "Parameters:\n  BootstrapBucketBaseName:\n    Type: String\n    Default: old\n"
        "  BootstrapS3Prefix:\n    Type: String\n    Default: artifacts/lca\n"
        "  BootstrapVersion:\n    Type: String\n    Default: 0.2.11\n"
        "Resources:\n  X:\n    Properties:\n      Key: ui-hash.zip\n      Hash: EDGE_AUTH_CODE_HASH_PLACEHOLDER\n"
    )
    stamped = publish_module._with_ai_stack_release_values(
        text,
        bucket_basename="base",
        release_prefix="lma/1.0/lma-ai-stack",
        version="1.0",
        ui_bundle="ui-0123.zip",
        edge_auth_code_hash="abc",
    )
    assert "Default: base" in stamped and "Default: lma/1.0/lma-ai-stack" in stamped
    assert "Default: 1.0" in stamped and "Key: ui-0123.zip" in stamped and "Hash: abc" in stamped


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs GNU coreutils' sha256sum")
def test_the_edge_auth_hash_is_the_one_the_makefile_computed():
    stack_dir = REPO_ROOT / "lma-ai-stack"
    shell = subprocess.run(
        "find source/lambda_functions/edge_auth_deployer -type f -name '*.py' -exec sha256sum {} \\; "
        "| LC_ALL=C sort | sha256sum | cut -c1-16",
        shell=True,
        cwd=stack_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert publish_module._edge_auth_code_hash(stack_dir) == shell


def test_py_compile_is_available_for_the_tree_script():
    # lambda_tree.py runs in the base image with the standard library only.
    assert lambda_tree.py_compile is py_compile


def test_a_layers_dotfiles_keep_their_names_and_a_whiteout_is_refused(tmp_path):
    def layer(names):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name in names:
                info = tarfile.TarInfo(name)
                archive.addfile(info, io.BytesIO(b""))
        buffer.seek(0)
        return tarfile.open(fileobj=buffer)

    root = tmp_path / "root"
    root.mkdir()
    lambda_build._extract(layer(["./.gitkeep", "./pkg/__init__.py"]), root)
    assert (root / ".gitkeep").is_file() and (root / "pkg" / "__init__.py").is_file()
    with pytest.raises(lambda_build.LambdaBuildError):
        lambda_build._extract(layer(["./.wh.gone"]), root)


# ── a plain template's zips and layers (the meeting assistant setup stack) ──

SETUP_TEMPLATE = """\
Resources:
  LibraryLayer:
    Type: AWS::Lambda::LayerVersion
    Properties:
      Content: ./library_layer
      CompatibleRuntimes:
        - python3.12
  SharedLayer:
    Type: AWS::Lambda::LayerVersion
    Properties:
      Content: ../shared/accessor
      CompatibleArchitectures:
        - arm64
        - x86_64
      CompatibleRuntimes:
        - python3.12
  FirstFunction:
    Type: AWS::Lambda::Function
    Properties:
      Runtime: python3.12
      Handler: first.handler
      Code: ./src
  SecondFunction:
    Type: AWS::Lambda::Function
    Properties:
      Runtime: python3.12
      Handler: second.handler
      Code: ./src
  Inline:
    Type: AWS::Lambda::Function
    Properties:
      Runtime: python3.12
      Handler: index.handler
      Code:
        ZipFile: "def handler(e, c): pass"
"""


@pytest.fixture
def setup_stack(tmp_path):
    root = tmp_path / "repo"
    stack = root / "setup-stack"
    (stack / "src").mkdir(parents=True)
    (stack / "src" / "first.py").write_text("def handler(e, c):\n    return 1\n")
    (stack / "src" / "second.py").write_text("def handler(e, c):\n    return 2\n")
    library = stack / "library_layer"
    library.mkdir()
    (library / "requirements.txt").write_text("")
    # What an earlier publish's pip install left there, and what a desktop adds.
    (library / ".DS_Store").write_text("")
    (library / "__pycache__").mkdir()
    (library / "python" / "stale").mkdir(parents=True)
    (library / "python" / "stale" / "__init__.py").write_text("STALE = 1\n")
    accessor = root / "shared" / "accessor" / "accessor"
    accessor.mkdir(parents=True)
    (accessor.parent / "requirements.txt").write_text("# no third-party packages\n")
    (accessor / "__init__.py").write_text("VALUE = 1\n")
    (accessor / "test_accessor.py").write_text("def test_x():\n    pass\n")
    (stack / "template.yaml").write_text(SETUP_TEMPLATE)
    return stack


def _setup_zips(setup_stack, text=None):
    if text is not None:
        (setup_stack / "template.yaml").write_text(text)
    return lambda_build.discover_template_zips(setup_stack / "template.yaml", "setup-stack")


def test_a_layer_is_built_as_an_image_of_its_files_compiled_for_opt_python():
    text = lambda_build.layer_dockerfile()
    assert "lambda_tree.py /src /out /opt/python" in text
    assert text.splitlines()[-2:] == ["FROM scratch", "COPY --from=function /out/ /python/"]
    assert images.parse_base_images(text) == ["public.ecr.aws/lambda/python:3.12"]


def test_a_plain_templates_functions_and_layers_are_one_package_per_directory(setup_stack):
    found = _setup_zips(setup_stack)
    assert sorted(found) == ["FirstFunction", "LibraryLayer", "SecondFunction", "SharedLayer"]
    assert found["FirstFunction"] is found["SecondFunction"]
    function, library, shared = found["FirstFunction"], found["LibraryLayer"], found["SharedLayer"]
    assert (function.kind, function.logical_id, function.architecture) == ("zip", "src", "x86_64")
    assert (library.kind, shared.kind) == ("layer", "layer")
    assert shared.source == (setup_stack.parent / "shared" / "accessor").resolve()
    # Only a layer built from its requirements leaves out what pip wrote there before,
    # even when the source of a layer's modules has a requirements file too.
    assert "python" in library.skip and shared.skip == ()
    assert {p.template for p in found.values()} == {"setup-stack"}


@pytest.mark.parametrize(
    "change, message",
    [
        (("Runtime: python3.12\n      Handler: first", "Runtime: python3.11\n      Handler: first"), "only python3.12"),
        (("Content: ./library_layer\n      CompatibleRuntimes:\n        - python3.12",
          "Content: ./library_layer\n      CompatibleRuntimes:\n        - python3.11"), "CompatibleRuntimes"),
        (("Code: ./src\n  SecondFunction", "Code: ./missing\n  SecondFunction"), "is not a directory"),
    ],
)
def test_a_plain_template_that_cannot_be_built_as_declared_is_refused(setup_stack, change, message):
    old, new = change
    assert old in SETUP_TEMPLATE
    with pytest.raises(lambda_build.LambdaBuildError, match=message):
        _setup_zips(setup_stack, SETUP_TEMPLATE.replace(old, new, 1))


def test_the_layers_and_the_shared_function_zip_are_built_once_each(setup_stack, tmp_path):
    docker = FakeDocker()
    found = _setup_zips(setup_stack)
    packages = list({id(p): p for p in found.values()}.values())
    builder = lambda_build.Builder(
        setup_stack,
        tmp_path / "work",
        runner=docker,
        log=lambda _l: None,
        resolver=lambda _ref: BASE_DIGEST,
        stack_name="setup-stack",
    )
    result = builder.build(packages, tmp_path / "layout")
    assert len(docker.builds) == 3 and result.images == {}
    assert sorted(result.zips) == ["setup-stack:accessor", "setup-stack:library_layer", "setup-stack:src"]
    context = tmp_path / "work" / "contexts" / "zip.setup-stack.library_layer" / "function"
    assert sorted(p.name for p in context.iterdir()) == ["requirements.txt"]
    with zipfile.ZipFile(result.zips["setup-stack:accessor"]) as archive:
        names = archive.namelist()
    assert "python/accessor/__init__.py" in names
    assert not any("test_accessor" in n for n in names)
    with zipfile.ZipFile(result.zips["setup-stack:src"]) as archive:
        assert {"first.py", "second.py"} <= set(archive.namelist())


def test_local_artifacts_replace_only_the_named_resources_code_or_content():
    text = (
        "Resources:\n  Layer:\n    Type: AWS::Lambda::LayerVersion\n    Properties:\n"
        "      Content: ./layer\n  Fn:\n    Type: AWS::Lambda::Function\n    Properties:\n"
        "      Code: ./src\n  Other:\n    Type: AWS::Lambda::Function\n    Properties:\n"
        "      Code: ./other\nOutputs: {}\n"
    )
    stamped = publish_module._with_local_artifacts(
        text, "t.yaml", {"Layer": Path("/w/layer-1.zip"), "Fn": Path("/w/src-2.zip")}
    )
    assert "Content: /w/layer-1.zip" in stamped and "Code: /w/src-2.zip" in stamped
    assert "Code: ./other" in stamped
    with pytest.raises(publish_module.LMAPublishError):
        publish_module._with_local_artifacts(text, "t.yaml", {"Missing": Path("/w/x.zip")})


def test_the_meeting_assistant_setup_stack_is_buildable():
    stack = REPO_ROOT / "lma-meetingassist-setup-stack"
    found = lambda_build.discover_template_zips(stack / "template.yaml", stack.name)
    by_id = {logical_id: package.logical_id for logical_id, package in found.items()}
    assert by_id == {
        "Boto3Layer": "boto3_layer",
        "ConfigurationLayer": "configuration_layer",
        "StrandsLayer": "strands_layer",
        "StrandsMeetingAssistFunction": "src",
        "TroubleshootingAgentFunction": "src",
        "SetupFunction": "src",
    }
    assert found["ConfigurationLayer"].source == (
        REPO_ROOT / "lma-ai-stack" / "source" / "lambda_layers" / "configuration_layer"
    )
    assert found["ConfigurationLayer"].skip == ()
    definition = next(d for d in publish_module.STACK_DEFINITIONS if d.name == stack.name)
    assert definition.package_type == publish_module.StackPackageType.LAMBDA_ZIPS


def test_an_image_context_carries_the_repository_notices(tmp_path):
    """Every Lambda image holds LMA's THIRD-PARTY-LICENSES.txt, NOTICE and LICENSE."""
    builder = lambda_build.Builder(REPO_ROOT / "lma-ai-stack", tmp_path)
    image = next(p for p in lambda_build.discover(AI_DEPLOYMENT) if p.kind == "image")

    spec = builder._spec(image.image_key, image, lambda_build.image_dockerfile(image.layers))

    for name in lambda_build.NOTICE_FILES:
        assert (spec.context / "notices" / name).read_bytes() == (REPO_ROOT / name).read_bytes()
    # ...and the SOURCES.txt of the spec's lambda group.
    from lma_sdk._core.sources import spec as sources_spec

    expected = sources_spec.render_notice(sources_spec.load_spec(REPO_ROOT), lambda_build.SOURCES_GROUP)
    assert (spec.context / "notices" / "SOURCES.txt").read_text(encoding="utf-8") == expected


def test_an_image_context_carries_the_base_images_missing_licence_files(tmp_path):
    """gdbm and libxcrypt in the base image's /var/lang ship without their licence texts,
    so every image carries them in /usr/share/doc/lma/<name>/, as the spec pins them."""
    from lma_sdk._core.sources import spec as sources_spec

    builder = lambda_build.Builder(REPO_ROOT / "lma-ai-stack", tmp_path)
    image = next(p for p in lambda_build.discover(AI_DEPLOYMENT) if p.kind == "image")
    spec = builder._spec(image.image_key, image, lambda_build.image_dockerfile(image.layers))

    pinned = {
        item.path: item
        for package in sources_spec.load_spec(REPO_ROOT).for_group(lambda_build.SOURCES_GROUP)
        for item in package.licence_files
        if item.copy
    }
    assert sorted(pinned) == [
        "usr/share/doc/lma/gdbm/COPYING",
        "usr/share/doc/lma/libxcrypt/AUTHORS",
        "usr/share/doc/lma/libxcrypt/COPYING.LIB",
        "usr/share/doc/lma/libxcrypt/LICENSING",
    ]
    for path, item in pinned.items():
        data = (spec.context / "notices" / path.removeprefix("usr/share/doc/lma/")).read_bytes()
        assert hashlib.sha256(data).hexdigest() == item.sha256
    # The COPY of notices/ puts them there.
    assert "COPY notices/ /usr/share/doc/lma/" in lambda_build.image_dockerfile(image.layers)


def test_a_licence_file_that_differs_from_its_pin_is_refused(stack, tmp_path):
    (tmp_path / LICENCE_COPIES / "gdbm" / "COPYING").write_text("not the GPL\n")
    builder = _builder(stack, tmp_path, FakeDocker())

    with pytest.raises(lambda_build.LambdaBuildError, match="gdbm.*SHA-256"):
        builder.build(_discover(stack), tmp_path / "layout")


def test_the_lambda_images_attribution_names_each_base_image_component_with_a_licence_file():
    """THIRD-PARTY-LICENSES.txt, which every image carries, has an entry for each
    base-image component the spec names a licence file for, naming where it is."""
    from lma_sdk._core.sources import spec as sources_spec

    text = (REPO_ROOT / "THIRD-PARTY-LICENSES.txt").read_text(encoding="utf-8")
    entries = text.split("\n----------------\n")
    packages = [
        p for p in sources_spec.load_spec(REPO_ROOT).for_group(lambda_build.SOURCES_GROUP) if p.licence_files
    ]
    assert sorted(p.name for p in packages) == ["gdbm", "libxcrypt", "readline"]
    for package in packages:
        (entry,) = [e for e in entries if e.lstrip().startswith("** ") and package.name in e.strip().split("\n", 1)[0].lower()]
        assert package.version in entry
        for item in package.licence_files:
            assert f"/{item.path.rsplit('/', 1)[0]}/" in entry


def test_a_checkout_without_the_notices_is_refused_by_name(stack, tmp_path):
    (tmp_path / "NOTICE").unlink()
    builder = _builder(stack, tmp_path, FakeDocker())

    with pytest.raises(lambda_build.LambdaBuildError, match="NOTICE"):
        builder.build(_discover(stack), tmp_path / "layout")
