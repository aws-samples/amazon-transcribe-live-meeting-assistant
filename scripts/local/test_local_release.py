# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The local deployment's release and bundle (scripts/local/local_release.py,
docs/local-deployment-distribution.md), and ./lma-local in bundle mode, run
against a stand-in `docker` that records what it is asked. No Docker, no AWS."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_release

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "local-deployment" / "docker-compose.yml"
REGISTRY = "registry.example.com/lma-local"
DYNAMODB = "public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local:3.3.2"
DIGESTS = {
    "asr": "sha256:" + "a" * 64,
    "server": "sha256:" + "b" * 64,
    "transcriber": "sha256:" + "c" * 64,
    "vp": "sha256:" + "d" * 64,
}
UPSTREAM = {DYNAMODB: "sha256:" + "e" * 64}


def _compose_json() -> str:
    """What `docker compose config --format json` gives, from the real file."""
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    out = {}
    for name, spec in services.items():
        spec = dict(spec)
        if "build" in spec:
            build = dict(spec["build"])
            args = {
                k: str(v).replace(
                    "${LMA_LOCAL_ASR_BUNDLE:-fastconformer-titanet-small}",
                    "fastconformer-titanet-small",
                )
                for k, v in (build.get("args") or {}).items()
            }
            build["args"] = args
            spec["build"] = build
        out[name] = spec
    return json.dumps({"services": out})


def _builds():
    return local_release.compose_images("fastconformer-titanet-small", _compose_json())


# ── what a release builds ───────────────────────────────────────────────────


def test_a_release_builds_what_the_compose_file_builds_and_not_the_published_images() -> None:
    builds, upstream = _builds()
    assert sorted(builds) == ["asr", "server", "transcriber", "vp"]
    assert upstream == [DYNAMODB]


def test_the_asr_image_follows_the_chosen_bundle() -> None:
    builds, _ = _builds()
    assert builds["asr"]["args"]["ASR_BUNDLE"] == "fastconformer-titanet-small"
    with pytest.raises(local_release.ReleaseError):
        local_release.compose_images("parakeet-tdt-v3-titanet-small", _compose_json())


def _bake(**kw):
    builds, _ = _builds()
    args = {
        "registry": REGISTRY,
        "version": "1.2.3",
        "commit": "abc123",
        "created": "2026-12-29T00:00:00Z",
        "asr_bundle": "fastconformer-titanet-small",
        "platforms": ["linux/amd64", "linux/arm64"],
        "single_repo": False,
        "notice_root": "/tmp/notice",
        "output": "push",
    }
    args.update(kw)
    return local_release.bake_definition(builds, **args)


def test_the_virtual_participant_is_built_without_its_deploy_time_components() -> None:
    args = _bake()["target"]["vp-base"]["args"]
    assert args["LMA_DEPLOY_TIME_COMPONENTS"] == "omit"
    dockerfile = (REPO / "lma-virtual-participant-stack" / "backend" / "Dockerfile").read_text()
    # The default keeps the components in the image a checkout builds.
    assert "ARG LMA_DEPLOY_TIME_COMPONENTS=install" in dockerfile


def test_every_released_image_is_multi_platform_labelled_and_carries_the_notices() -> None:
    bake = _bake()
    assert bake["group"]["default"]["targets"] == ["asr", "server", "transcriber", "vp"]
    for name in ("asr", "server", "transcriber", "vp"):
        target = bake["target"][name]
        assert target["platforms"] == ["linux/amd64", "linux/arm64"]
        assert target["contexts"] == {
            "base": f"target:{name}-base",
            "sources": f"target:{name}-sources",
        }
        assert target["dockerfile"] == "Dockerfile.notice"
        labels = target["labels"]
        assert labels["org.opencontainers.image.version"] == "1.2.3"
        assert labels["org.opencontainers.image.revision"] == "abc123"
        assert labels["org.opencontainers.image.licenses"].startswith("MIT-0")
        assert target["tags"] == [f"{REGISTRY}/lma-local-{name}:1.2.3"]
        assert target["output"] == ["type=image,push=true"]
        assert "type=sbom" in target["attest"]
    assert (
        bake["target"]["asr"]["labels"]["com.amazonaws.lma.local.asr-bundle"]
        == "fastconformer-titanet-small"
    )


def test_the_transcribers_ffmpeg_source_is_taken_once_from_its_own_build_stage() -> None:
    bake = _bake(ffmpeg_source_dir="/out/sources/ffmpeg")
    targets = bake["target"]
    assert "ffmpeg-source" in bake["group"]["default"]["targets"]
    stage = targets["transcriber-ffmpeg-build"]
    base = targets["transcriber-base"]
    # The image's own build, so the stage (and its download) is shared with it.
    for key in ("context", "dockerfile", "args"):
        assert stage[key] == base[key], key
    assert stage["target"] == "ffmpeg-build"
    source = targets["ffmpeg-source"]
    assert source["dockerfile"] == "Dockerfile.ffmpeg-source"
    assert source["contexts"] == {"ffmpeg-build": "target:transcriber-ffmpeg-build"}
    assert source["output"] == ["type=local,dest=/out/sources/ffmpeg"]
    # One source package for every platform.
    assert stage["platforms"] == source["platforms"] == ["linux/amd64"]
    dockerfile = (
        REPO / "lma-websocket-transcriber-stack" / "source" / "app" / "Dockerfile"
    ).read_text()
    assert "AS ffmpeg-build" in dockerfile
    assert "apt-get source ffmpeg" in dockerfile
    # Where Dockerfile.ffmpeg-source reads the stage's files, and where the image has them.
    assert "mkdir -p /src && cd /src" in dockerfile
    assert "> /usr/local/share/doc/ffmpeg/SOURCE.txt" in dockerfile
    assert (
        "COPY --from=ffmpeg-build /usr/local/share/doc/ffmpeg/ /usr/share/doc/lma/ffmpeg/"
        in dockerfile
    )
    stage_file = (REPO / "local-deployment" / "release" / "Dockerfile.ffmpeg-source").read_text()
    assert "FROM ffmpeg-build AS build" in stage_file
    assert "cd /src" in stage_file
    assert "/usr/local/share/doc/ffmpeg/SOURCE.txt" in stage_file
    sources = (REPO / "local-deployment" / "release" / "Dockerfile.sources").read_text()
    assert "/usr/share/doc/lma/ffmpeg/SOURCE.txt" in sources
    assert "ffmpeg-source.txt" in sources
    # Without a destination no source target is built.
    assert "ffmpeg-source" not in _bake()["target"]


def test_one_repository_holds_every_image_with_the_single_repo_layout() -> None:
    bake = _bake(single_repo=True)
    assert bake["target"]["server"]["tags"] == [f"{REGISTRY}:server-1.2.3"]


def test_an_archive_is_one_platform_in_the_form_docker_load_reads() -> None:
    bake = _bake(output="archive", platforms=["linux/arm64"], archive_dir="/out/images-arm64")
    assert bake["target"]["vp"]["output"] == ["type=docker,dest=/out/images-arm64/vp.tar"]
    assert "attest" not in bake["target"]["vp"]
    with pytest.raises(ValueError):
        _bake(output="archive")


def test_a_registry_on_this_machine_is_pushed_to_over_http() -> None:
    bake = _bake(registry="localhost:5000/lma")
    assert bake["target"]["server"]["output"] == ["type=image,push=true,registry.insecure=true"]


@pytest.mark.parametrize(
    "registry",
    [
        "public.ecr.aws/example/lma",
        "lma",
        "Registry.Example.com/x",
        "registry.example.com/x y",
        "",
    ],
)
def test_public_and_malformed_registries_are_refused(registry) -> None:
    with pytest.raises(local_release.ReleaseError):
        local_release.check_registry(registry)


@pytest.mark.parametrize("registry", ["ghcr.io/example-org", "localhost:5000/lma", f"{REGISTRY}/"])
def test_private_registries_are_accepted(registry) -> None:
    assert local_release.check_registry(registry) == registry.rstrip("/")


def test_the_pushed_digests_are_read_from_the_build_metadata() -> None:
    metadata = {n: {"containerimage.digest": d} for n, d in DIGESTS.items()}
    assert local_release.digests_from_metadata(metadata, DIGESTS) == DIGESTS
    del metadata["vp"]
    with pytest.raises(local_release.ReleaseError):
        local_release.digests_from_metadata(metadata, DIGESTS)


def test_an_asr_bundle_that_is_not_redistributable_needs_an_opt_in() -> None:
    catalog = json.loads(local_release.CATALOG.read_text())
    restricted = [b["id"] for b in catalog["bundles"] if b.get("redistributable") is not True]
    assert restricted, "the catalog has no restricted bundle to test with"
    with pytest.raises(local_release.ReleaseError):
        local_release.asr_bundle_entry(restricted[0])
    local_release.asr_bundle_entry(restricted[0], allow_restricted=True)


def test_the_asr_image_attributes_each_of_its_models() -> None:
    entry, models = local_release.asr_bundle_entry("fastconformer-titanet-small")
    assert [m["id"] for m in models] == [
        "fastconformer-streaming-en-480ms-int8",
        "titanet-small",
        "pyannote-segmentation-3-0",
    ]
    notice = local_release.asr_models_notice("fastconformer-titanet-small", entry, models)
    assert "https://creativecommons.org/licenses/by/4.0/" in notice
    assert (
        "https://huggingface.co/nvidia/stt_en_fastconformer_hybrid_large_streaming_multi" in notice
    )
    assert "k2-fsa" in notice


# ── the bundle ──────────────────────────────────────────────────────────────


def _bundle_compose() -> dict:
    text = local_release.bundle_compose(COMPOSE.read_text(), set(DIGESTS), UPSTREAM)
    return yaml.safe_load(text)


def test_the_bundle_compose_file_builds_nothing_and_names_each_image_by_digest() -> None:
    services = _bundle_compose()["services"]
    for name, spec in services.items():
        assert "build" not in spec, name
    assert services["lma"]["image"].startswith("${LMA_LOCAL_IMAGE_SERVER:?")
    assert services["vp"]["image"].startswith("${LMA_LOCAL_IMAGE_VP:?")
    # AWS's own image, where AWS publishes it, pinned by digest.
    assert services["dynamodb"]["image"] == f"{DYNAMODB}@{UPSTREAM[DYNAMODB]}"
    assert services["dynamodb-volume"]["image"] == f"{DYNAMODB}@{UPSTREAM[DYNAMODB]}"


def test_the_bundle_publishes_the_same_loopback_ports_as_the_repository() -> None:
    source = yaml.safe_load(COMPOSE.read_text())["services"]
    bundle = _bundle_compose()["services"]
    for name in source:
        assert bundle[name].get("ports") == source[name].get("ports"), name
    for spec in bundle.values():
        for port in spec.get("ports") or []:
            assert str(port).startswith("127.0.0.1:")


def test_a_published_image_without_a_digest_is_refused() -> None:
    with pytest.raises(local_release.ReleaseError):
        local_release.bundle_compose(COMPOSE.read_text(), set(DIGESTS), {})


def _spec() -> dict:
    return json.loads(local_release.VP_COMPONENTS_SPEC.read_text())


def test_the_bundle_overlay_installs_the_components_once_and_mounts_them_read_only() -> None:
    overlay = yaml.safe_load((local_release.RELEASE_DIR / "docker-compose.bundle.yml").read_text())
    mounts = local_release.vp_component_mounts(_spec())
    assert mounts == [
        "/opt/lma-ffmpeg",
        "/opt/cloakbrowser",
        "/srv/node_modules/@zoom/meetingsdk",
        "/srv/node_modules/@azure/communication-calling",
        "/srv/node_modules/@azure/communication-calling-effects",
    ]
    installer = overlay["services"]["vp-components"]
    assert installer["entrypoint"] == ["python3", "/opt/lma-components/install_components.py"]
    assert installer["profiles"] == ["vp"]
    assert "ports" not in installer
    assert sorted(v.split(":", 1)[1] for v in installer["volumes"]) == sorted(
        [*mounts, local_release.VP_COMPONENTS_STATE_IN_IMAGE]
    )
    vp = overlay["services"]["vp"]
    assert sorted(v.split(":")[1] for v in vp["volumes"]) == sorted(mounts)
    assert all(v.endswith(":ro") for v in vp["volumes"])
    assert vp["depends_on"]["vp-components"]["condition"] == "service_completed_successfully"


def test_the_vp_release_image_carries_the_installer_and_owns_its_mount_points(tmp_path) -> None:
    builds, _ = _builds()
    local_release.stage_notice_contexts(
        tmp_path, list(builds), "fastconformer-titanet-small", False
    )
    ctx = tmp_path / "vp"
    assert sorted(p.name for p in (ctx / "components").iterdir()) == [
        "deploy-time-components.json",
        "install_components.py",
        "lma_vp_components.py",
    ]
    dockerfile = (ctx / "Dockerfile.notice").read_text()
    for mount in local_release.vp_component_mounts(_spec()):
        assert mount in dockerfile
    assert "chown 1000:1000" in dockerfile
    assert dockerfile.rstrip().endswith("USER appuser")
    # The other images get the plain notice Dockerfile.
    assert "components" not in (tmp_path / "server" / "Dockerfile.notice").read_text()


def _installer_modules(tmp_path):
    """The VP image's installer and the stand-in components module, importable
    with no boto3, as they are in the image."""
    code = tmp_path / "code"
    code.mkdir()
    (code / "lma_vp_components.py").write_text(
        local_release.vp_components_module(local_release.VP_COMPONENTS_CODE.read_text())
    )
    (code / "install_components.py").write_text(
        (local_release.RELEASE_DIR / "vp" / "install_components.py").read_text()
    )
    sys.path.insert(0, str(code))
    try:
        for name in ("lma_vp_components", "install_components"):
            sys.modules.pop(name, None)
        import install_components  # noqa: PLC0415

        return install_components
    finally:
        sys.path.remove(str(code))


def test_the_components_module_imports_without_boto3(tmp_path) -> None:
    code = local_release.vp_components_module(local_release.VP_COMPONENTS_CODE.read_text())
    assert "boto3" not in code.split(local_release.OCI_ECR_STUBS)[0]
    assert "from lma_sdk" not in code
    module = _installer_modules(tmp_path).components
    assert module.resolve_components(_spec(), "amd64").components


def _fake_component_spec(tmp_path) -> tuple[dict, dict]:
    """A spec of two small components, as deploy-time-components.json has them,
    and what each URL serves."""
    served = {}

    def tarball(name: str, files: dict, prefix: str) -> tuple[bytes, str]:
        path = tmp_path / f"{name}.tgz"
        with tarfile.open(path, "w:gz") as tar:
            for rel, (data, mode) in files.items():
                info = tarfile.TarInfo(prefix + rel)
                info.size, info.mode = len(data), mode
                tar.addfile(info, __import__("io").BytesIO(data))
        return path.read_bytes(), hashlib.sha256(path.read_bytes()).hexdigest()

    browser, browser_sha = tarball(
        "browser", {"chrome": (b"#!/bin/sh\n", 0o755), "lib.so": (b"x", 0o644)}, ""
    )
    sdk, sdk_sha = tarball(
        "sdk", {"package.json": (b"{}", 0o644), "dist/sdk.js": (b"1", 0o644)}, "package/"
    )
    served["https://github.com/example/browser.tar.gz"] = browser
    served["https://registry.npmjs.org/sdk/-/sdk-1.0.0.tgz"] = sdk
    spec = {
        "schemaVersion": 1,
        "image": "virtual-participant",
        "owner": {"uid": 1000, "gid": 1000, "user": "appuser", "group": "appuser"},
        "directories": [
            {"path": "opt", "uid": 0, "gid": 0, "mode": "0755"},
            {"path": "opt/cloakbrowser", "uid": 1000, "gid": 1000, "mode": "0755"},
            {"path": "srv", "uid": 1000, "gid": 1000, "mode": "0755"},
            {"path": "srv/node_modules", "uid": 1000, "gid": 1000, "mode": "0755"},
        ],
        "components": [
            {
                "name": "browser",
                "architectures": {
                    arch: {
                        "url": "https://github.com/example/browser.tar.gz",
                        "sha256": browser_sha,
                        "size": len(browser),
                        "path": "opt/cloakbrowser/chromium-1",
                    }
                    for arch in ("amd64", "arm64")
                },
                "executables": ["chrome"],
            },
            {
                "name": "sdk",
                "url": "https://registry.npmjs.org/sdk/-/sdk-1.0.0.tgz",
                "sha256": sdk_sha,
                "size": len(sdk),
                "path": "srv/node_modules/sdk",
                "strip": "package/",
            },
        ],
    }
    return spec, served


class _FakeOpener:
    def __init__(self, served: dict):
        self.served, self.calls = served, []

    def open(self, request, timeout=None):
        self.calls.append(request.full_url)
        return __import__("io").BytesIO(self.served[request.full_url])


def test_the_installer_puts_each_component_at_its_path_then_downloads_nothing(tmp_path) -> None:
    installer = _installer_modules(tmp_path)
    spec, served = _fake_component_spec(tmp_path)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    root, state = tmp_path / "root", tmp_path / "state"
    state.mkdir()
    opener = _FakeOpener(served)
    assert installer.install(spec_path, root, state, opener=opener) == 0
    chrome = root / "opt" / "cloakbrowser" / "chromium-1" / "chrome"
    assert chrome.read_bytes() == b"#!/bin/sh\n" and os.access(chrome, os.X_OK)
    assert (root / "srv" / "node_modules" / "sdk" / "dist" / "sdk.js").read_bytes() == b"1"
    assert len(opener.calls) == 2
    assert installer.install(spec_path, root, state, opener=opener) == 0
    assert len(opener.calls) == 2  # nothing downloaded the second time


def _deb(package: str, entries: list) -> bytes:
    """A .deb as dpkg-deb writes it (ar of debian-binary, control.tar.xz and
    data.tar.xz); entries are (name, bytes, mode) or (name, ("link", target), mode)."""
    import io

    def tar_xz(items) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:xz") as out:
            for name, data, mode in items:
                info = tarfile.TarInfo(name)
                info.mode = mode
                if isinstance(data, tuple):
                    info.type, info.linkname = tarfile.SYMTYPE, data[1]
                    out.addfile(info)
                else:
                    info.size = len(data)
                    out.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    control = f"Package: {package}\nVersion: 1.0-1\nArchitecture: amd64\n".encode()
    out = io.BytesIO(b"!<arch>\n")
    out.seek(0, 2)
    for name, data in (
        ("debian-binary", b"2.0\n"),
        ("control.tar.xz", tar_xz([("./control", control, 0o644)])),
        ("data.tar.xz", tar_xz(entries)),
    ):
        out.write(f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode())
        out.write(data + (b"\n" if len(data) % 2 else b""))
    return out.getvalue()


def test_the_installer_unpacks_ffmpegs_debian_packages_and_removes_their_download(
    tmp_path, monkeypatch
) -> None:
    installer = _installer_modules(tmp_path)
    monkeypatch.setattr(installer, "architecture", lambda machine=None: "amd64")
    spec, served = _fake_component_spec(tmp_path)
    ffmpeg = _deb("ffmpeg", [("./usr/bin/ffmpeg", b"ffmpeg binary", 0o755)])
    libav = _deb(
        "libavcodec61",
        [
            ("./usr/lib/x86_64-linux-gnu/libavcodec.so.61.1", b"codec", 0o644),
            ("./usr/lib/x86_64-linux-gnu/libavcodec.so.61", ("link", "libavcodec.so.61.1"), 0o777),
        ],
    )
    packages = []
    for name, data in (("ffmpeg", ffmpeg), ("libavcodec61", libav)):
        url = f"debian/20261206T150553Z/pool/main/f/ffmpeg/{name}_1.0-1_amd64.deb"
        served["https://snapshot.debian.org/archive/" + url] = data
        packages.append(
            {
                "package": name,
                "version": "1.0-1",
                "url": url,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
        )
    spec["directories"] += [
        {"path": p, "uid": 0, "gid": 0, "mode": "0755"} for p in ("var", "var/lib", "var/lib/dpkg")
    ]
    spec["components"].insert(
        0,
        {
            "name": "ffmpeg (Debian packages)",
            "kind": "debian",
            "path": "opt/lma-ffmpeg",
            "uid": 0,
            "gid": 0,
            "statusDirectory": "var/lib/dpkg/status.d",
            "baseUrl": "https://snapshot.debian.org/archive/",
            "exclude": [],
            "include": [],
            "architectures": {"amd64": {"packages": packages}},
        },
    )
    assert local_release.vp_component_mounts(spec)[0] == "/opt/lma-ffmpeg"
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    root, state = tmp_path / "root", tmp_path / "state"
    state.mkdir()
    opener = _FakeOpener(served)
    assert installer.install(spec_path, root, state, opener=opener) == 0
    tree = root / "opt" / "lma-ffmpeg"
    binary = tree / "usr" / "bin" / "ffmpeg"
    assert binary.read_bytes() == b"ffmpeg binary" and os.access(binary, os.X_OK)
    link = tree / "usr" / "lib" / "x86_64-linux-gnu" / "libavcodec.so.61"
    assert link.is_symlink() and link.read_bytes() == b"codec"
    assert "ffmpeg 1.0-1" in (tree / "DEBIAN-PACKAGES.txt").read_text()
    # Only what is under a component's path reaches its volume; the downloaded
    # packages (a directory) are removed with the rest of the work directory.
    assert not (root / "var").exists()
    assert sorted(p.name for p in state.iterdir()) == ["installed.json"]
    calls = len(opener.calls)
    assert calls == 4
    assert installer.install(spec_path, root, state, opener=opener) == 0
    assert len(opener.calls) == calls  # nothing downloaded the second time


def test_the_installer_refuses_a_download_that_does_not_match_its_pin(tmp_path) -> None:
    installer = _installer_modules(tmp_path)
    spec, served = _fake_component_spec(tmp_path)
    served["https://registry.npmjs.org/sdk/-/sdk-1.0.0.tgz"] = b"not the pinned tarball"
    spec["components"][1]["size"] = len(b"not the pinned tarball")
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    root, state = tmp_path / "root", tmp_path / "state"
    state.mkdir()
    with pytest.raises(installer.components.ChecksumError):
        installer.install(spec_path, root, state, opener=_FakeOpener(served))
    assert not (state / "installed.json").exists()


def _write_bundle(out: Path, version: str = "1.2.3", **kw) -> dict:
    args = {
        "version": version,
        "commit": "abc123",
        "created": "2026-12-29T00:00:00Z",
        "registry": REGISTRY,
        "single_repo": False,
        "asr_bundle": "fastconformer-titanet-small",
        "names": list(DIGESTS),
        "digests": DIGESTS,
        "upstream": UPSTREAM,
        "platforms": ["linux/amd64", "linux/arm64"],
    }
    args.update(kw)
    return local_release.write_bundle(out, **args)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_bundle_holds_the_launcher_compose_presets_readme_and_licences_and_no_source(
    tmp_path,
) -> None:
    paths = _write_bundle(tmp_path)
    root = paths["dir"]
    files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    for f in (
        "lma-local",
        "images.env",
        "config.env",
        "manifest.json",
        "README.md",
        "SHA256SUMS",
        "compose/docker-compose.yml",
        "compose/docker-compose.aws.yml",
        "compose/docker-compose.transcribe.yml",
        "compose/docker-compose.bundle.yml",
        "licenses/LICENSE",
        "licenses/NOTICE",
        "licenses/THIRD-PARTY-LICENSES.txt",
        "licenses/THIRD_PARTY_NOTICES.md",
        "licenses/GPL-2.0.txt",
        "licenses/LGPL-2.1.txt",
        "licenses/ASR_MODELS.md",
    ):
        assert f in files, f
    assert not [f for f in files if f.endswith((".py", ".ts", ".js", ".mjs", ".tsx", ".jsx"))]
    assert "1.2.3" in (root / "README.md").read_text()
    assert "@VERSION@" not in (root / "README.md").read_text()
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["images"]["server"]["digest"] == DIGESTS["server"]
    assert manifest["upstreamImages"] == UPSTREAM


def test_every_file_of_the_bundle_is_in_its_checksums(tmp_path) -> None:
    root = _write_bundle(tmp_path)["dir"]
    listed = {}
    for line in (root / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        listed[name] = digest
    files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} - {
        "SHA256SUMS"
    }
    assert set(listed) == files
    for name, digest in listed.items():
        assert _sha256(root / name) == digest


FFMPEG_VERSION = "7:5.1.8-0+deb12u1"
FFMPEG_LISTED = {
    "ffmpeg_5.1.8.orig.tar.xz": b"upstream release",
    "ffmpeg_5.1.8.orig.tar.xz.asc": b"upstream signature",
    "ffmpeg_5.1.8-0+deb12u1.debian.tar.xz": b"debian patches",
}


def _dsc(listed: dict) -> bytes:
    """A .dsc listing the files, as Debian writes it."""
    lines = ["Format: 3.0 (quilt)", "Source: ffmpeg", "Checksums-Sha256:"]
    for name, data in listed.items():
        lines.append(f" {hashlib.sha256(data).hexdigest()} {len(data)} {name}")
    lines.append("Files:")
    return ("\n".join(lines) + "\n").encode()


FFMPEG_FILES = {**FFMPEG_LISTED, "ffmpeg_5.1.8-0+deb12u1.dsc": _dsc(FFMPEG_LISTED)}


def _source_txt(files: dict, *, leave_out: str = "") -> str:
    """The SOURCE.txt the transcriber's ffmpeg-build stage writes: each of the four
    files, the signature included, with its SHA-256 (less ``leave_out``)."""
    lines = [f"built from the Debian source package ffmpeg {FFMPEG_VERSION}"]
    for name, data in files.items():
        if name != leave_out:
            lines += [f"  {name}", f"    SHA-256 {hashlib.sha256(data).hexdigest()}"]
    return "\n".join(lines) + "\n"


def _sources(tmp_path: Path, image_files: dict | None = None) -> Path:
    """A release's work/sources: the FFmpeg source package and the transcriber's
    source list for two platforms, as a pushed release writes them."""
    sources = tmp_path / "sources"
    ffmpeg = sources / "ffmpeg"
    ffmpeg.mkdir(parents=True)
    for name, data in FFMPEG_FILES.items():
        (ffmpeg / name).write_bytes(data)
    (ffmpeg / "SOURCE.txt").write_text(_source_txt(FFMPEG_FILES))
    for platform in ("linux_amd64", "linux_arm64"):
        d = sources / "transcriber" / platform
        d.mkdir(parents=True)
        (d / "debian-packages.tsv").write_text("glibc\t2.36-9\tlibc6\t2.36-9\tamd64\n")
        (d / "ffmpeg-source.txt").write_text(_source_txt(image_files or FFMPEG_FILES))
    return sources


def test_the_bundle_ships_the_source_package_the_transcribers_ffmpeg_was_built_from(
    tmp_path,
) -> None:
    root = _write_bundle(tmp_path / "out", sources_dir=_sources(tmp_path))["dir"]
    shipped = root / "licenses" / "sources" / "ffmpeg"
    for name, data in FFMPEG_FILES.items():
        assert (shipped / name).read_bytes() == data
    assert (shipped / "SOURCE.txt").is_file()
    assert (root / "licenses/sources/transcriber/linux_arm64/ffmpeg-source.txt").is_file()
    sums = (root / "SHA256SUMS").read_text()
    for name in FFMPEG_FILES:
        assert f"  licenses/sources/ffmpeg/{name}\n" in sums


def test_a_bundle_is_refused_when_its_ffmpeg_source_is_not_the_one_the_image_names(
    tmp_path,
) -> None:
    other = dict(FFMPEG_FILES)
    other["ffmpeg_5.1.8-0+deb12u1.debian.tar.xz"] = b"other patches"
    with pytest.raises(local_release.ReleaseError, match="not the one the transcriber"):
        _write_bundle(tmp_path / "out", sources_dir=_sources(tmp_path, other))


def test_a_bundle_is_refused_when_the_image_does_not_name_the_signature(tmp_path) -> None:
    sources = _sources(tmp_path)
    listing = sources / "transcriber" / "linux_amd64" / "ffmpeg-source.txt"
    listing.write_text(_source_txt(FFMPEG_FILES, leave_out="ffmpeg_5.1.8.orig.tar.xz.asc"))
    with pytest.raises(local_release.ReleaseError, match=r"orig\.tar\.xz\.asc"):
        _write_bundle(tmp_path / "out", sources_dir=sources)


def test_a_bundle_is_refused_when_a_file_does_not_match_the_source_packages_dsc(
    tmp_path,
) -> None:
    sources = _sources(tmp_path / "a")
    (sources / "ffmpeg" / "ffmpeg_5.1.8.orig.tar.xz.asc").write_bytes(b"another signature")
    with pytest.raises(local_release.ReleaseError, match="does not have the SHA-256"):
        _write_bundle(tmp_path / "a" / "out", sources_dir=sources)
    sources = _sources(tmp_path / "b")
    (sources / "ffmpeg" / "ffmpeg_5.1.8.orig.tar.xz.asc").unlink()
    with pytest.raises(
        local_release.ReleaseError, match=r"expected one ffmpeg_\*\.orig\.tar\.xz\.asc"
    ):
        _write_bundle(tmp_path / "b" / "out", sources_dir=sources)
    sources = _sources(tmp_path / "c")
    (sources / "ffmpeg" / "notes.txt").write_text("not part of the source package")
    with pytest.raises(local_release.ReleaseError, match="does not"):
        _write_bundle(tmp_path / "c" / "out", sources_dir=sources)


def test_a_bundle_is_refused_when_one_platforms_transcriber_names_no_ffmpeg_source(
    tmp_path,
) -> None:
    sources = _sources(tmp_path)
    (sources / "transcriber" / "linux_arm64" / "ffmpeg-source.txt").unlink()
    with pytest.raises(local_release.ReleaseError, match="linux_arm64"):
        _write_bundle(tmp_path / "out", sources_dir=sources)


def test_a_bundle_is_refused_without_the_transcribers_ffmpeg_source(tmp_path) -> None:
    sources = _sources(tmp_path)
    (sources / "ffmpeg" / "ffmpeg_5.1.8-0+deb12u1.dsc").unlink()
    with pytest.raises(local_release.ReleaseError, match=r"expected one ffmpeg_\*\.dsc"):
        _write_bundle(tmp_path / "out", sources_dir=sources)
    with pytest.raises(local_release.ReleaseError, match="expected one"):
        _write_bundle(tmp_path / "out", sources_dir=tmp_path / "missing")


def test_no_notice_of_the_local_deployment_offers_source_on_request() -> None:
    """Source is shipped (the transcriber's FFmpeg) or named at Debian, never
    offered on request."""
    release = REPO / "local-deployment" / "release"
    for path in (
        release / "licenses" / "THIRD_PARTY_NOTICES.md",
        release / "bundle" / "README.md",
        release / "Dockerfile.sources",
        release / "Dockerfile.ffmpeg-source",
        REPO / "docs" / "local-deployment-distribution.md",
    ):
        text = path.read_text().lower()
        for phrase in ("written offer", "three years", "request a copy", "on request"):
            assert phrase not in text, (path.name, phrase)
    notices = (release / "licenses" / "THIRD_PARTY_NOTICES.md").read_text()
    assert "licenses/sources/ffmpeg/" in notices
    assert "https://ffmpeg.org/releases/ffmpeg-" in notices
    assert "https://snapshot.debian.org/package/" in notices


def test_the_tar_and_zip_hold_the_same_files_with_the_launcher_executable(
    tmp_path,
) -> None:
    paths = _write_bundle(tmp_path)
    with tarfile.open(paths["tar.gz"]) as tar:
        members = {m.name: m for m in tar.getmembers() if m.isfile()}
    with zipfile.ZipFile(paths["zip"]) as z:
        zipped = {i.filename: i for i in z.infolist() if not i.is_dir()}
    assert set(members) == set(zipped)
    assert members["lma-local-1.2.3/lma-local"].mode & stat.S_IXUSR
    assert (zipped["lma-local-1.2.3/lma-local"].external_attr >> 16) & stat.S_IXUSR
    assert all(m.uid == 0 and not m.uname for m in members.values())


def test_the_release_checksums_and_update_pointer_name_the_archive(tmp_path) -> None:
    paths = _write_bundle(tmp_path, update_url_base="https://example.internal/lma/")
    sums = dict(reversed(line.split("  ", 1)) for line in paths["sums"].read_text().splitlines())
    assert sums["lma-local-1.2.3.tar.gz"] == _sha256(paths["tar.gz"])
    assert sums["lma-local-1.2.3.zip"] == _sha256(paths["zip"])
    latest = paths["latest"].read_text()
    assert "LMA_LOCAL_BUNDLE_VERSION=1.2.3\n" in latest
    assert "LMA_LOCAL_BUNDLE_URL=https://example.internal/lma/lma-local-1.2.3.tar.gz\n" in latest
    assert f"LMA_LOCAL_BUNDLE_SHA256={_sha256(paths['tar.gz'])}\n" in latest


@pytest.mark.parametrize(
    "line",
    [
        "AWS_SECRET_ACCESS_KEY=abc",
        "export AWS_SESSION_TOKEN='abc'",
        "LMA_LOCAL_PASSWORD=hunter22",
        "AWS_BEARER_TOKEN_BEDROCK=abc",
        # An access key id, assembled here so no key-shaped literal is in the source.
        "# key " + "AKIA" + "ABCDEFGHIJKLMNOP",
    ],
)
def test_a_preset_file_with_a_credential_is_refused(tmp_path, line) -> None:
    config = tmp_path / "it.env"
    config.write_text(f"LMA_LOCAL_AWS_REGION=eu-west-1\n{line}\n")
    with pytest.raises(local_release.ReleaseError):
        _write_bundle(tmp_path / "out", config_file=config)


def test_a_preset_file_may_name_a_profile_and_leave_credential_settings_empty(
    tmp_path,
) -> None:
    config = tmp_path / "it.env"
    config.write_text("AWS_PROFILE=lma\nAWS_SECRET_ACCESS_KEY=\n")
    root = _write_bundle(tmp_path / "out", config_file=config)["dir"]
    assert (root / "config.env").read_text() == config.read_text()


def test_the_shipped_presets_hold_no_credential() -> None:
    text = (local_release.RELEASE_DIR / "bundle" / "config.env").read_text()
    local_release.scan_for_secrets("config.env", text)


# ── ./lma-local in a bundle ─────────────────────────────────────────────────

FAKE_DOCKER = r"""#!/bin/sh
printf 'CALL %s\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
    info) [ "${2:-}" = "--format" ] && echo "${FAKE_DOCKER_ARCH:-x86_64}"; exit 0 ;;
    load) exit 0 ;;
    login) cat > /dev/null; exit 0 ;;
    compose)
        [ -n "${FAKE_DOCKER_FAIL:-}" ] && case "$*" in *"$FAKE_DOCKER_FAIL"*) exit 1 ;; esac
        case "$*" in
            *"version --short"*) echo 2.39.2; exit 0 ;;
            *" ps -q"*) [ -n "${FAKE_DOCKER_RUNNING:-}" ] && echo 0123456789ab; exit 0 ;;
            *" exec "*) echo '{"ok": true}'; exit 0 ;;
        esac
        env | grep '^LMA_LOCAL_\(IMAGE_\|PORT=\)' | sed 's/^/ENV /' >> "$FAKE_DOCKER_LOG"
        for arg in "$@"; do printf 'ARG[%s]\n' "$arg" >> "$FAKE_DOCKER_LOG"; done
        exit 0 ;;
esac
exit 0
"""


def _environment(tmp_path: Path, **extra) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LMA_LOCAL_", "AWS_"))}
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        FAKE_DOCKER_LOG=str(tmp_path / "docker.log"),
        HOME=str(tmp_path / "home"),
        LMA_LOCAL_AWS="off",
    )
    env.update(extra)
    return env


def _install(tmp_path: Path, version: str = "1.2.3", **kw) -> Path:
    """A bundle unpacked into an empty directory, as an end user would."""
    out = tmp_path / f"release-{version}"
    paths = _write_bundle(out, version=version, **kw)
    home = tmp_path / "install"
    home.mkdir(exist_ok=True)
    with tarfile.open(paths["tar.gz"]) as tar:
        tar.extractall(home, filter="data")
    return home / f"lma-local-{version}"


def _run(root: Path, env: dict, *args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(root / "lma-local"), *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=check,
    )


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "docker.log"
    return log.read_text().splitlines() if log.exists() else []


def test_up_in_a_bundle_installs_the_vp_components_before_it_starts_anything(tmp_path) -> None:
    root = _install(tmp_path)
    _run(root, _environment(tmp_path), "up")
    calls = [c for c in _calls(tmp_path) if c.startswith("CALL compose")]
    install = next(i for i, c in enumerate(calls) if " run --rm --no-deps -T vp-components" in c)
    start = next(i for i, c in enumerate(calls) if " up -d " in c)
    assert install < start


def test_up_in_a_bundle_stops_when_the_vp_components_cannot_be_installed(tmp_path) -> None:
    root = _install(tmp_path)
    env = _environment(tmp_path, FAKE_DOCKER_FAIL="vp-components")
    result = _run(root, env, "up", check=False)
    assert result.returncode != 0
    assert "registry.npmjs.org" in result.stderr and "LMA_LOCAL_VP=off" in result.stderr
    assert not [c for c in _calls(tmp_path) if " up -d " in c]


def test_up_in_a_bundle_pulls_by_digest_and_never_builds(tmp_path) -> None:
    root = _install(tmp_path)
    result = _run(root, _environment(tmp_path), "up")
    assert "Release:   1.2.3" in result.stdout
    calls = _calls(tmp_path)
    compose_calls = [c for c in calls if c.startswith("CALL compose")]
    assert not [c for c in compose_calls if " build" in c]
    assert any(" pull --quiet" in c for c in compose_calls)
    assert any(" up -d --remove-orphans --no-build" in c for c in compose_calls)
    assert all(
        f"{root}/compose/docker-compose.bundle.yml" in c
        for c in compose_calls
        if "version" not in c
    )
    assert f"ENV LMA_LOCAL_IMAGE_SERVER={REGISTRY}/lma-local-server@{DIGESTS['server']}" in calls
    assert f"ENV LMA_LOCAL_IMAGE_VP={REGISTRY}/lma-local-vp@{DIGESTS['vp']}" in calls


def test_a_mirror_serves_the_same_digests(tmp_path) -> None:
    root = _install(tmp_path, single_repo=True)
    _run(
        root,
        _environment(tmp_path, LMA_LOCAL_REGISTRY="mirror.example.com/lma"),
        "pull",
    )
    assert f"ENV LMA_LOCAL_IMAGE_ASR=mirror.example.com/lma@{DIGESTS['asr']}" in _calls(tmp_path)


def test_the_bundle_presets_apply_under_the_users_own_settings_and_the_shell(
    tmp_path,
) -> None:
    config = tmp_path / "it.env"
    config.write_text("LMA_LOCAL_PORT=8000\nLMA_LOCAL_AWS_REGION=eu-west-1\nLMA_LOCAL_VP_SLOTS=2\n")
    root = _install(tmp_path, config_file=config)
    (root / ".lma-local").mkdir()
    (root / ".lma-local" / "config.env").write_text("LMA_LOCAL_PORT=9000\nLMA_LOCAL_VP_SLOTS=3\n")
    env = _environment(tmp_path, LMA_LOCAL_VP_SLOTS="4")
    lines = _run(root, env, "settings").stdout.splitlines()
    assert "LMA_LOCAL_AWS_REGION=eu-west-1" in lines  # the preset
    assert "LMA_LOCAL_PORT=9000" in lines  # the user's file over the preset
    assert "LMA_LOCAL_VP_SLOTS=4" in lines  # the shell over both


def test_a_bundle_refuses_another_asr_bundle_than_its_release_has(tmp_path) -> None:
    root = _install(tmp_path)
    env = _environment(tmp_path, LMA_LOCAL_ASR_BUNDLE="parakeet-tdt-v3-titanet-small")
    result = _run(root, env, "up", check=False)
    assert result.returncode != 0
    assert "fastconformer-titanet-small" in result.stderr


def test_version_names_the_release(tmp_path) -> None:
    root = _install(tmp_path)
    out = _run(root, _environment(tmp_path), "version").stdout
    assert "LMA local deployment 1.2.3 (release bundle)" in out
    assert "Commit:    abc123" in out


def test_release_and_load_are_refused_where_they_do_not_apply(tmp_path) -> None:
    root = _install(tmp_path)
    assert _run(root, _environment(tmp_path), "release", check=False).returncode != 0
    result = _run(root, _environment(tmp_path), "load", check=False)
    assert result.returncode != 0 and "no image archives" in result.stderr
    result = subprocess.run(
        ["sh", str(REPO / "lma-local"), "update"],
        env=_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0 and "release bundle" in result.stderr


def test_update_from_a_file_installs_the_new_release_and_keeps_the_users_files(
    tmp_path,
) -> None:
    root = _install(tmp_path, "1.2.3")
    (root / ".lma-local").mkdir()
    (root / ".lma-local" / "config.env").write_text("LMA_LOCAL_PORT=9000\n")
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4")
    result = _run(root, _environment(tmp_path), "update", str(new["tar.gz"]))
    assert "Installed release 1.2.4 (was 1.2.3)" in result.stdout
    assert "LMA_LOCAL_RELEASE_VERSION=1.2.4" in (root / "images.env").read_text()
    assert (root / ".lma-local" / "config.env").read_text() == "LMA_LOCAL_PORT=9000\n"
    assert (
        "LMA_LOCAL_RELEASE_VERSION=1.2.3"
        in (root / ".lma-local" / "previous" / "images.env").read_text()
    )
    assert os.access(root / "lma-local", os.X_OK)
    # Not running before, so not started.
    assert "Start it with ./lma-local up." in result.stdout
    # The same release again is a no-op without --force.
    again = _run(root, _environment(tmp_path), "update", str(new["tar.gz"]))
    assert "already installed" in again.stdout


def test_update_restarts_a_running_deployment_with_the_new_images(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(
        tmp_path / "release-1.2.4",
        version="1.2.4",
        digests={**DIGESTS, "server": "sha256:" + "f" * 64},
    )
    env = _environment(tmp_path, FAKE_DOCKER_RUNNING="1")
    result = _run(root, env, "update", str(new["tar.gz"]))
    assert "Restarting it with the new images" in result.stdout
    assert f"ENV LMA_LOCAL_IMAGE_SERVER={REGISTRY}/lma-local-server@sha256:{'f' * 64}" in _calls(
        tmp_path
    )


def test_update_refuses_a_bundle_that_does_not_match_its_checksum(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4")
    result = _run(
        root,
        _environment(tmp_path),
        "update",
        str(new["tar.gz"]),
        "0" * 64,
        check=False,
    )
    assert result.returncode != 0 and "does not match" in result.stderr
    assert "LMA_LOCAL_RELEASE_VERSION=1.2.3" in (root / "images.env").read_text()


def test_update_refuses_a_file_without_a_checksum(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4")
    lone = tmp_path / "lone" / "bundle.tar.gz"
    lone.parent.mkdir()
    lone.write_bytes(new["tar.gz"].read_bytes())
    result = _run(root, _environment(tmp_path), "update", str(lone), check=False)
    assert result.returncode != 0 and "no checksum" in result.stderr


def test_update_follows_the_it_teams_update_pointer(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4")
    env = _environment(tmp_path, LMA_LOCAL_UPDATE_URL=f"file://{new['latest']}")
    result = _run(root, env, "update")
    assert "Installed release 1.2.4" in result.stdout
    assert "is the newest" in _run(root, env, "update").stdout


def test_update_refuses_a_malformed_pointer_and_plain_http(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    pointer = tmp_path / "latest.env"
    pointer.write_text(
        "LMA_LOCAL_BUNDLE_VERSION=1.2.4\nLMA_LOCAL_BUNDLE_URL=x.tar.gz\nLMA_LOCAL_BUNDLE_SHA256=$(id)\n"
    )
    result = _run(
        root,
        _environment(tmp_path, LMA_LOCAL_UPDATE_URL=f"file://{pointer}"),
        "update",
        check=False,
    )
    assert result.returncode != 0 and "malformed" in result.stderr
    result = _run(
        root,
        _environment(tmp_path, LMA_LOCAL_UPDATE_URL="http://example.com/latest.env"),
        "update",
        check=False,
    )
    assert result.returncode != 0 and "https://" in result.stderr


def test_update_refuses_a_bundle_whose_files_do_not_match_its_own_checksums(
    tmp_path,
) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4")
    # Tamper with a file inside, and give the tampered archive's own checksum.
    (new["dir"] / "compose" / "docker-compose.yml").write_text("services: {}\n")
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(tampered, "w:gz") as tar:
        tar.add(new["dir"], arcname=new["dir"].name)
    result = _run(
        root,
        _environment(tmp_path),
        "update",
        str(tampered),
        _sha256(tampered),
        check=False,
    )
    assert result.returncode != 0 and "SHA256SUMS" in result.stderr


def test_load_checks_and_loads_the_archives_then_up_runs_them_by_tag(tmp_path) -> None:
    archives_dir = tmp_path / "release-1.2.3" / "images-amd64"
    archives_dir.mkdir(parents=True)
    archives = {}
    for name in DIGESTS:
        f = archives_dir / f"{name}.tar"
        f.write_bytes(name.encode() * 100)
        archives[f"images-amd64/{name}.tar"] = _sha256(f)
    root = _install(tmp_path, "1.2.3", digests=None, archives={"amd64": archives})
    env = _environment(tmp_path)
    # Archives only: nothing to pull until they are loaded.
    result = _run(root, env, "up", check=False)
    assert result.returncode != 0 and "./lma-local load" in result.stderr
    result = _run(root, env, "load", str(tmp_path / "release-1.2.3"))
    assert "Loaded the 4 images of release 1.2.3 (amd64)" in result.stdout
    assert sum(1 for c in _calls(tmp_path) if c.startswith("CALL load -q -i")) == 4
    _run(root, env, "up")
    calls = _calls(tmp_path)
    assert not [c for c in calls if " pull " in c]
    assert f"ENV LMA_LOCAL_IMAGE_SERVER={REGISTRY}/lma-local-server:1.2.3" in calls


def test_load_refuses_an_archive_that_does_not_match(tmp_path) -> None:
    archives_dir = tmp_path / "release-1.2.3" / "images-amd64"
    archives_dir.mkdir(parents=True)
    (archives_dir / "server.tar").write_bytes(b"other")
    root = _install(
        tmp_path,
        "1.2.3",
        digests=None,
        archives={"amd64": {"images-amd64/server.tar": "0" * 64}},
    )
    result = _run(
        root,
        _environment(tmp_path),
        "load",
        str(tmp_path / "release-1.2.3"),
        check=False,
    )
    assert result.returncode != 0 and "does not match" in result.stderr
    assert not (root / ".lma-local" / "loaded-images.env").exists()


def test_smoke_in_a_bundle_streams_the_recording_its_server_image_carries(tmp_path) -> None:
    root = _install(tmp_path)
    _run(root, _environment(tmp_path), "smoke")
    calls = _calls(tmp_path)
    assert "ARG[/opt/lma/fixtures/stereo-demo-call.wav]" in calls
    assert not [c for c in calls if c.startswith("ARG[-v]")]


def test_smoke_in_a_checkout_mounts_the_recording_as_one_argument_whatever_its_path(
    tmp_path,
) -> None:
    checkout = tmp_path / "my checkout"
    (checkout / "local-deployment").mkdir(parents=True)
    for f in ("docker-compose.yml", "docker-compose.aws.yml", "docker-compose.transcribe.yml"):
        (checkout / "local-deployment" / f).write_text((REPO / "local-deployment" / f).read_text())
    fixture = (
        checkout / "utilities" / "load-simulator" / "lma_load" / "fixtures" / "stereo-demo-call.wav"
    )
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(b"RIFF")
    (checkout / "lma-local").write_text((REPO / "lma-local").read_text())
    _run(checkout, _environment(tmp_path), "smoke")
    calls = _calls(tmp_path)
    i = calls.index("ARG[-v]")
    assert calls[i + 1] == f"ARG[{fixture}:/smoke/recording.wav:ro]"
    assert "ARG[/smoke/recording.wav]" in calls


def test_version_works_before_an_archive_release_is_loaded(tmp_path) -> None:
    root = _install(
        tmp_path, "1.2.3", digests=None, archives={"amd64": {"images-amd64/server.tar": "0" * 64}}
    )
    out = _run(root, _environment(tmp_path), "version").stdout
    assert "LMA local deployment 1.2.3 (release bundle)" in out


def test_update_to_an_archive_release_says_to_load_it_instead_of_starting(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(
        tmp_path / "release-1.2.4",
        version="1.2.4",
        digests=None,
        archives={"amd64": {"images-amd64/server.tar": "0" * 64}},
    )
    result = _run(
        root, _environment(tmp_path, FAKE_DOCKER_RUNNING="1"), "update", str(new["tar.gz"])
    )
    assert "./lma-local load" in result.stdout
    assert "Restarting" not in result.stdout


def test_a_dry_run_release_prints_a_bake_file_with_string_labels(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(local_release, "compose_config", lambda asr_bundle: _compose_json())
    monkeypatch.setattr(local_release, "git_commit", lambda allow_dirty: "abc123")
    code = local_release.main(
        [
            "release",
            "--registry",
            REGISTRY,
            "--version",
            "1.2.3",
            "--dry-run",
            "--out",
            str(tmp_path),
        ]
    )
    assert code == 0
    bake = json.loads(capsys.readouterr().out)
    created = bake["target"]["server"]["labels"]["org.opencontainers.image.created"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created)
    assert bake["target"]["vp-base"]["args"]["LMA_DEPLOY_TIME_COMPONENTS"] == "omit"


def test_a_pointer_fetched_over_https_may_not_send_the_bundle_from_a_file(tmp_path) -> None:
    root = _install(tmp_path, "1.2.3")
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4")
    pointer = tmp_path / "served-latest.env"
    pointer.write_text(
        "LMA_LOCAL_BUNDLE_VERSION=1.2.4\n"
        f"LMA_LOCAL_BUNDLE_URL=file://{new['tar.gz']}\n"
        f"LMA_LOCAL_BUNDLE_SHA256={_sha256(new['tar.gz'])}\n"
    )
    env = _environment(tmp_path, LMA_LOCAL_UPDATE_URL="https://updates.example.com/lma/latest.env")
    # A stand-in curl that serves the pointer for the https:// address.
    curl = tmp_path / "bin" / "curl"
    curl.write_text(f'#!/bin/sh\nwhile [ "$1" != "-o" ]; do shift; done\ncp "{pointer}" "$2"\n')
    curl.chmod(0o755)
    result = _run(root, env, "update", check=False)
    assert result.returncode != 0 and "only https://" in result.stderr
    assert "LMA_LOCAL_RELEASE_VERSION=1.2.3" in (root / "images.env").read_text()


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("github.com/docker/buildx v0.19.3 48d6a39", (0, 19)),
        ("github.com/docker/buildx 0.12.2-m.2 e9943654", (0, 12)),
        ("", (0, 0)),
    ],
)
def test_the_buildx_version_is_read_from_its_own_output(text, version) -> None:
    assert local_release.buildx_version(text) == version


def test_a_buildx_that_checks_paths_is_granted_only_the_release_directory(tmp_path) -> None:
    out = tmp_path / "1.2.3"
    args = (tmp_path / "b.json", tmp_path / "m.json", out)
    new = local_release.bake_command("lma", *args, (0, 19))
    assert new[-2:] == [f"--allow=fs.read={out}", f"--allow=fs.write={out}"]
    old = local_release.bake_command("lma", *args, (0, 12))
    assert not [a for a in old if a.startswith("--allow")]


def test_the_restart_after_an_update_uses_the_new_releases_presets(tmp_path) -> None:
    old_presets, new_presets = tmp_path / "old.env", tmp_path / "new.env"
    old_presets.write_text("LMA_LOCAL_PORT=8000\n")
    new_presets.write_text("LMA_LOCAL_PORT=9000\n")
    root = _install(tmp_path, "1.2.3", config_file=old_presets)
    new = _write_bundle(tmp_path / "release-1.2.4", version="1.2.4", config_file=new_presets)
    _run(root, _environment(tmp_path, FAKE_DOCKER_RUNNING="1"), "update", str(new["tar.gz"]))
    ports = {c for c in _calls(tmp_path) if c.startswith("ENV LMA_LOCAL_PORT=")}
    assert ports == {"ENV LMA_LOCAL_PORT=9000"}


def test_bundle_refuses_a_checkout_at_another_commit_than_the_release(
    tmp_path, monkeypatch
) -> None:
    images = tmp_path / "images.json"
    images.write_text(json.dumps({"commit": "0" * 40}))
    monkeypatch.setattr(local_release, "git_commit", lambda allow_dirty: "f" * 40)
    assert local_release.main(["bundle", "--images", str(images)]) == 2


def test_an_upstream_digest_is_read_from_the_top_level_descriptor_and_retried() -> None:
    calls = []
    answers = [
        subprocess.CompletedProcess([], 1, "", "toomanyrequests: Data limit exceeded"),
        subprocess.CompletedProcess([], 0, json.dumps({"digest": UPSTREAM[DYNAMODB]}), ""),
    ]

    def run(cmd, **kw):
        calls.append(cmd)
        return answers.pop(0)

    slept = []
    assert (
        local_release.resolve_upstream_digest(DYNAMODB, run=run, sleep=slept.append)
        == UPSTREAM[DYNAMODB]
    )
    assert calls[0][-3:] == ["--format", "{{json .Manifest}}", DYNAMODB]
    assert slept == [5]


def test_an_upstream_digest_that_cannot_be_read_stops_the_release() -> None:
    def run(cmd, **kw):
        return subprocess.CompletedProcess([], 1, "", "toomanyrequests")

    with pytest.raises(local_release.ReleaseError, match="toomanyrequests"):
        local_release.resolve_upstream_digest(DYNAMODB, waits=(1, 2), run=run, sleep=lambda s: None)
