#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Build the local deployment once and hand it to end users
(docs/local-deployment-distribution.md).

`release` builds the images the local deployment's compose file builds (asr,
server, transcriber, vp) for linux/amd64 and linux/arm64 with `docker buildx
bake`, pushes them to a registry (and, with --archive, also writes them as
per-architecture image archives for `./lma-local load`), records their
digests, and writes the bundle: the `lma-local` launcher, a compose file that
names each image by digest and builds nothing, the IT presets, a README and
the licence files, as lma-local-<version>.tar.gz and .zip with a SHA256SUMS
file and an update pointer (lma-local-latest.env).

Images the compose file does not build (DynamoDB Local, from AWS's own
registry) are not rebuilt or pushed: the bundle names them where they are
published, pinned by digest, and each machine pulls them from there.

The Virtual Participant's image is built without its deploy-time components
(LMA_DEPLOY_TIME_COMPONENTS=omit: the CloakBrowser Chromium build, the Zoom
Meeting SDK and the Azure Communication Services calling SDK): `./lma-local up`
installs them on the user's machine, from their publishers, before anything
starts (compose/docker-compose.bundle.yml, local-deployment/release/vp/).

`bundle` writes the bundle again from a release's images.json, without building.

Only the standard library is used, so an IT machine needs Python 3.9+, git and
Docker with buildx.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO / "local-deployment"
RELEASE_DIR = COMPOSE_DIR / "release"
CATALOG = REPO / "lma-asr-microvm-stack" / "source" / "catalog.json"
SOURCE_URL = "https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant"
DEFAULT_PLATFORMS = ("linux/amd64", "linux/arm64")
DEFAULT_ASR_BUNDLE = "fastconformer-titanet-small"
DEFAULT_BUILDER = "lma-local-release"
NOTICE_DIR_IN_IMAGE = "/usr/share/doc/lma-local"

# A compose service's image name, where it is not the service's own.
IMAGE_NAMES = {"lma": "server"}

# What a release changes in an image's build, by image: the Virtual Participant
# leaves out the components that are fetched from their publishers where LMA is
# installed (lma-virtual-participant-stack/deploy-time-components.json: the
# CloakBrowser Chromium build, the Zoom Meeting SDK, the Azure Communication
# Services calling SDK and effects package, and ffmpeg with the Debian packages
# only it uses), and records the commit.
RELEASE_BUILD_ARGS = {
    "vp": {"LMA_DEPLOY_TIME_COMPONENTS": "omit", "BUILD_SOURCE": "lma-local-release"},
}

# Those components, and the code a stack's ImageBootstrap adds them with, which
# the bundle's vp-components service runs on the user's machine.
VP_COMPONENTS_SPEC = REPO / "lma-virtual-participant-stack" / "deploy-time-components.json"
VP_COMPONENTS_CODE = (
    REPO / "lib" / "lma_sdk" / "lma_sdk" / "_core" / "image_bootstrap" / "components.py"
)
VP_COMPONENTS_DIR_IN_IMAGE = "/opt/lma-components"
VP_COMPONENTS_STATE_IN_IMAGE = "/var/lib/lma-components"
# What components.py imports from oci_ecr.py (which needs boto3), for the parts of
# it the installer does not call: the image manifest and registry code.
INLINE_BEGIN = "# lma-inline: begin source-only imports"
INLINE_END = "# lma-inline: end source-only imports"
OCI_ECR_STUBS = """\
# Stand-ins for the names components.py imports from oci_ecr.py, used only by its
# image manifest and registry code, which the local installer does not run.
MANIFEST_MEDIA_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)


class OciEcrError(Exception):
    pass


class LayoutError(OciEcrError):
    pass


class AwsCallError(OciEcrError):
    pass


class LayoutSource:
    pass


class Copier:
    pass
"""

# The org.opencontainers.image.licenses label: LMA's own code is MIT-0; the
# third-party software in each image is described in the notices it carries.
IMAGE_LICENSE = "MIT-0 AND LicenseRef-LMA-Third-Party-Notices"

TITLES = {
    "asr": "LMA local deployment: streaming speech recognition and diarization",
    "server": "LMA local deployment: web UI, API and functions",
    "transcriber": "LMA local deployment: WebSocket transcriber",
    "vp": "LMA local deployment: Virtual Participant (third-party components installed by lma-local up)",
}

# Files of the repository copied into every image and into the bundle.
LICENSE_FILES = ("LICENSE", "NOTICE", "THIRD-PARTY-LICENSES.txt")
RELEASE_LICENSE_FILES = ("THIRD_PARTY_NOTICES.md", "GPL-2.0.txt", "LGPL-2.1.txt")

# The transcriber's FFmpeg is built from Debian's ffmpeg source package
# (lma-websocket-transcriber-stack/source/app/Dockerfile, stage `ffmpeg-build`);
# a bundle ships that source package (its .dsc and every file the .dsc lists)
# in licenses/sources/<FFMPEG_SOURCE_DIR>/, beside the SOURCE.txt that names
# the four files (the upstream release, its signature, Debian's patches and the
# .dsc) with their SHA-256s.
FFMPEG_SOURCE_DIR = "ffmpeg"
FFMPEG_BUILD_STAGE = "ffmpeg-build"
FFMPEG_SOURCE_SUFFIXES = (".orig.tar.xz", ".orig.tar.xz.asc", ".debian.tar.xz", ".dsc")

# Settings that hold a credential or a password: never in a shipped file.
SECRET_SETTINGS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "LMA_LOCAL_BEDROCK_API_KEY",
    "LMA_LOCAL_PASSWORD",
)

# Registries every image pushed to is readable by anyone.
PUBLIC_REGISTRIES = ("public.ecr.aws",)

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
REGISTRY_RE = re.compile(
    r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]+)?(/[a-z0-9]+([._/-][a-z0-9]+)*)*$"
)
AWS_KEY_ID_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")


class ReleaseError(Exception):
    pass


def check_version(version: str) -> str:
    if not VERSION_RE.match(version):
        raise ReleaseError(f"version {version!r} must be letters, digits and . + _ - (64 at most)")
    return version


def check_registry(registry: str) -> str:
    registry = registry.rstrip("/")
    host = registry.split("/", 1)[0]
    if not REGISTRY_RE.match(registry) or not ("." in host or ":" in host or host == "localhost"):
        raise ReleaseError(
            f"registry {registry!r} must be a registry host and an optional path, for example "
            "<account-id>.dkr.ecr.us-west-2.amazonaws.com/lma-local or ghcr.io/example-org"
        )
    if host in PUBLIC_REGISTRIES:
        raise ReleaseError(
            f"{host} is a public registry; push to a private registry that only your users can read"
        )
    return registry


def image_name(service: str) -> str:
    return IMAGE_NAMES.get(service, service)


def image_repository(registry: str, name: str, single_repo: bool) -> str:
    """The repository an image is pushed to: one per image, or all in one."""
    return registry if single_repo else f"{registry}/lma-local-{name}"


def image_tag(name: str, version: str, single_repo: bool) -> str:
    return f"{name}-{version}" if single_repo else version


def is_local_registry(registry: str) -> bool:
    host = registry.split("/", 1)[0].split(":", 1)[0]
    return host in ("localhost", "127.0.0.1")


# --- reading the build definitions --------------------------------------------


def compose_config(asr_bundle: str) -> str:
    env = dict(os.environ, LMA_LOCAL_ASR_BUNDLE=asr_bundle)
    return subprocess.run(
        [
            "docker",
            "compose",
            "--project-directory",
            str(COMPOSE_DIR),
            "-f",
            str(COMPOSE_DIR / "docker-compose.yml"),
            "--profile",
            "asr",
            "--profile",
            "vp",
            "config",
            "--format",
            "json",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout


def compose_images(asr_bundle: str, compose_json: str | None = None) -> tuple[dict, list]:
    """What local-deployment/docker-compose.yml builds, as docker compose
    resolves it (so a release builds exactly what `./lma-local up` builds), and
    the images it runs as published, which a release does not rebuild.

    Returns ({image name: {context, dockerfile, args}}, [published image refs])."""
    services = json.loads(compose_json or compose_config(asr_bundle))["services"]
    builds: dict = {}
    upstream: list = []
    for service, spec in sorted(services.items()):
        build = spec.get("build")
        if build:
            if "context" not in build:
                raise ReleaseError(f"the compose service {service!r} has no build context")
            builds[image_name(service)] = {
                "context": build["context"],
                "dockerfile": build.get("dockerfile", "Dockerfile"),
                "args": dict(build.get("args") or {}),
            }
        elif spec.get("image") and spec["image"] not in upstream:
            upstream.append(spec["image"])
    for name in builds:
        if name not in TITLES:
            raise ReleaseError(
                f"the compose file builds an image {name!r} the release does not know"
            )
    if "asr" in builds and builds["asr"]["args"].get("ASR_BUNDLE") != asr_bundle:
        raise ReleaseError(
            "the ASR image's ASR_BUNDLE build argument does not follow LMA_LOCAL_ASR_BUNDLE"
        )
    return builds, upstream


def asr_bundle_entry(asr_bundle: str, allow_restricted: bool = False) -> tuple[dict, list]:
    """The catalog's bundle, and the models it downloads into the ASR image.
    A bundle the catalog does not mark redistributable is refused unless the
    builder opts in (its weights end up in an image others receive)."""
    catalog = json.loads(CATALOG.read_text())
    bundles = {b["id"]: b for b in catalog["bundles"]}
    if asr_bundle not in bundles:
        raise ReleaseError(
            f"ASR bundle {asr_bundle!r} is not in catalog.json ({', '.join(sorted(bundles))})"
        )
    entry = bundles[asr_bundle]
    if entry.get("redistributable") is not True and not allow_restricted:
        raise ReleaseError(
            f"the catalog does not mark ASR bundle {asr_bundle!r} redistributable "
            f"({entry.get('licenceSummary', 'no licence summary')}); choose another bundle, or pass "
            "--allow-restricted-asr-bundle once you have the right to hand its models out"
        )
    models = {
        m["id"]: m
        for key in (
            "models",
            "speakerModels",
            "segmentationModels",
            "vadModels",
            "diarizerModels",
        )
        for m in catalog.get(key, [])
        if isinstance(m, dict) and m.get("id")
    }
    used = []
    for key, model_id in entry.items():
        if (key == "modelId" or key.endswith("ModelId")) and model_id and model_id != "none":
            if model_id not in models:
                raise ReleaseError(
                    f"ASR bundle {asr_bundle!r} names a model {model_id!r} the catalog lacks"
                )
            used.append(models[model_id])
    return entry, used


def asr_models_notice(asr_bundle: str, entry: dict, models: list) -> str:
    """The attribution the ASR image carries for the model files it holds."""
    lines = [
        f"# Speech and speaker models in this image (ASR bundle `{asr_bundle}`)",
        "",
        "The files in /opt/models were downloaded at build time from the sources below and",
        "checked against the SHA-256 in LMA's model catalog",
        "(lma-asr-microvm-stack/source/catalog.json). The ONNX files are conversions of the",
        "original models (some quantised to int8) published by the sherpa-onnx project",
        "(k2-fsa) or the source named; they were not otherwise modified.",
        "",
        f"Licence summary of the bundle: {entry.get('licenceSummary', 'not recorded')}.",
        "",
    ]
    for m in models:
        lines += [
            f"## {m.get('name', m['id'])}",
            "",
            f"- Catalog id: `{m['id']}`",
            f"- Licence: {m.get('license', 'not recorded')}",
        ]
        if m.get("licenseUrl"):
            lines.append(f"- Original model and licence terms: {m['licenseUrl']}")
        if m.get("url"):
            lines.append(f"- Downloaded from: {m['url']}")
        if str(m.get("license", "")).upper().startswith("CC-BY-4.0"):
            lines.append(
                "- Licensed under the Creative Commons Attribution 4.0 International licence: "
                "https://creativecommons.org/licenses/by/4.0/ . Changes: converted to ONNX "
                "(and, where the file name says int8, quantised) for sherpa-onnx."
            )
        lines.append("")
    return "\n".join(lines)


def resolve_upstream_digest(
    ref: str, waits=(5, 15, 30, 60, 120), run=subprocess.run, sleep=time.sleep
) -> str:
    """The digest an upstream image's tag names now, read from its registry.

    Only the top-level descriptor is asked for (the default output also fetches
    every platform's manifest), and a refusal is tried again after a longer pause
    each time: a public registry may throttle a machine that pulls a lot."""
    result = None
    for wait in (*waits, None):
        result = run(
            ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}", ref],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            try:
                digest = json.loads(result.stdout).get("digest", "")
            except ValueError:
                digest = ""
            if DIGEST_RE.match(digest):
                return digest
        if wait is None:
            break
        print(
            f"local_release: reading the digest of {ref} failed; trying again in {wait} s",
            flush=True,
        )
        sleep(wait)
    detail = (result.stderr or result.stdout).strip()[-300:] if result else ""
    raise ReleaseError(f"could not read the digest of {ref}: {detail}")


# --- the bake file ----------------------------------------------------------


def labels(name: str, version: str, commit: str, created: str, asr_bundle: str) -> dict:
    out = {
        "org.opencontainers.image.title": TITLES[name],
        "org.opencontainers.image.version": version,
        "org.opencontainers.image.revision": commit,
        "org.opencontainers.image.created": created,
        "org.opencontainers.image.source": SOURCE_URL,
        "org.opencontainers.image.url": f"{SOURCE_URL}/blob/main/docs/local-deployment-distribution.md",
        "org.opencontainers.image.vendor": "Amazon Web Services",
        "org.opencontainers.image.licenses": IMAGE_LICENSE,
        "com.amazonaws.lma.local.image": name,
        "com.amazonaws.lma.local.notices": f"{NOTICE_DIR_IN_IMAGE}/THIRD_PARTY_NOTICES.md",
    }
    if name == "asr":
        out["com.amazonaws.lma.local.asr-bundle"] = asr_bundle
    return out


def bake_definition(
    builds: dict,
    *,
    registry: str,
    version: str,
    commit: str,
    created: str,
    asr_bundle: str,
    platforms: list[str],
    single_repo: bool,
    notice_root: str,
    output: str,
    archive_dir: str | None = None,
    sources_dir: str | None = None,
    ffmpeg_source_dir: str | None = None,
    attest: bool = True,
) -> dict:
    """A `docker buildx bake` file. Each image is three targets:

    - `<name>-base`: its own Dockerfile, as the compose file builds it, with the
      release's build arguments (RELEASE_BUILD_ARGS);
    - `<name>-sources`: the Debian source packages and FFmpeg build in it
      (local-deployment/release/Dockerfile.sources), for the notices;
    - `<name>`: the base with the licence files, the notices and that source
      list added (local-deployment/release/Dockerfile.notice), and the labels;
      the one exported.

    output is "push" (a multi-platform image in the registry) or "archive" (one
    platform: an image archive `docker load` reads, in archive_dir). With
    sources_dir, the source lists are also written there, for the bundle. With
    ffmpeg_source_dir, the transcriber's FFmpeg source package is written there
    (Dockerfile.ffmpeg-source, from the transcriber's `ffmpeg-build` stage on the
    first platform, which the image's own build has already run): the same
    source package for every platform."""
    if output not in ("push", "archive"):
        raise ValueError(output)
    if output == "archive" and len(platforms) != 1:
        raise ValueError("an archive holds one platform")
    targets: dict = {}
    group = []
    for name, build in builds.items():
        args = dict(build["args"])
        args.update(RELEASE_BUILD_ARGS.get(name, {}))
        if name == "vp":
            args["GIT_COMMIT"] = commit
        targets[f"{name}-base"] = {
            "context": build["context"],
            "dockerfile": build["dockerfile"],
            "args": args,
            "platforms": platforms,
        }
        sources = {
            "context": str(Path(notice_root) / "common"),
            "dockerfile": "Dockerfile.sources",
            "contexts": {"base": f"target:{name}-base"},
            "platforms": platforms,
        }
        if sources_dir:
            sources["output"] = [f"type=local,dest={sources_dir}/{name}"]
            group.append(f"{name}-sources")
        targets[f"{name}-sources"] = sources
        repository = image_repository(registry, name, single_repo)
        target = {
            "context": str(Path(notice_root) / name),
            "dockerfile": "Dockerfile.notice",
            "contexts": {
                "base": f"target:{name}-base",
                "sources": f"target:{name}-sources",
            },
            "platforms": platforms,
            "labels": labels(name, version, commit, created, asr_bundle),
            "tags": [f"{repository}:{image_tag(name, version, single_repo)}"],
        }
        if output == "push":
            push = "type=image,push=true"
            if is_local_registry(registry):
                push += ",registry.insecure=true"
            target["output"] = [push]
            if attest:
                target["attest"] = ["type=provenance,mode=min", "type=sbom"]
        else:
            target["output"] = [f"type=docker,dest={archive_dir}/{name}.tar"]
        targets[name] = target
        group.append(name)
        if name == "transcriber" and ffmpeg_source_dir:
            targets[f"{name}-{FFMPEG_BUILD_STAGE}"] = {
                "context": build["context"],
                "dockerfile": build["dockerfile"],
                "target": FFMPEG_BUILD_STAGE,
                "args": args,
                "platforms": platforms[:1],
            }
            targets["ffmpeg-source"] = {
                "context": str(Path(notice_root) / "common"),
                "dockerfile": "Dockerfile.ffmpeg-source",
                "contexts": {FFMPEG_BUILD_STAGE: f"target:{name}-{FFMPEG_BUILD_STAGE}"},
                "platforms": platforms[:1],
                "output": [f"type=local,dest={ffmpeg_source_dir}"],
            }
            group.append("ffmpeg-source")
    return {"group": {"default": {"targets": group}}, "target": targets}


def digests_from_metadata(metadata: dict, names) -> dict:
    """The pushed digest of each image, from `bake --metadata-file`."""
    out = {}
    for name in names:
        digest = (metadata.get(name) or {}).get("containerimage.digest", "")
        if not DIGEST_RE.match(digest):
            raise ReleaseError(f"no pushed digest for the {name} image in the build metadata")
        out[name] = digest
    return out


# --- the bundle ---------------------------------------------------------------

BUNDLE_COMPOSE_HEADER = """\
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# The local deployment of LMA, as a release bundle: generated by
# scripts/local/local_release.py from local-deployment/docker-compose.yml, with
# no build sections. Each LMA image is named by digest in ../images.env, which
# ./lma-local reads; images LMA does not build (DynamoDB Local) are named where
# their publisher publishes them, pinned by digest. Start it with
# ./lma-local up, not docker compose alone.
#
# Only two ports are published, both on the host's 127.0.0.1: the web UI and API
# (LMA_LOCAL_PORT) and the WebSocket transcriber (LMA_LOCAL_TRANSCRIBER_PORT).
# Everything else is reached only on this deployment's own network.
"""

IMAGE_LINE_RE = re.compile(r"^(    image:\s+)(&[A-Za-z0-9_-]+\s+)?(\S+)\s*$")


def bundle_compose(text: str, built: set, upstream_digests: dict) -> str:
    """local-deployment/docker-compose.yml without its build sections: each
    image LMA builds named by the variable ./lma-local sets from images.env,
    each published image pinned to the digest it had at release time."""
    out: list[str] = []
    service = None
    in_services = False
    skip_indent = None
    seen = set()
    body_started = False
    for line in text.splitlines():
        if not body_started:
            # The source file's own header comment is replaced.
            if line.startswith("#") or not line.strip():
                continue
            body_started = True
        indent = len(line) - len(line.lstrip(" "))
        if skip_indent is not None:
            if line.strip() and indent <= skip_indent:
                skip_indent = None
            else:
                continue
        if indent == 0 and line.strip():
            in_services = line.rstrip() == "services:"
            service = None
        elif in_services and indent == 2 and re.match(r"^  [a-z][a-z0-9_-]*:\s*$", line):
            service = line.strip()[:-1]
        if in_services and service and indent == 4:
            if re.match(r"^    build:", line):
                skip_indent = 4
                continue
            m = IMAGE_LINE_RE.match(line)
            if m:
                prefix, anchor, ref = m.group(1), m.group(2) or "", m.group(3)
                name = image_name(service)
                if name in built:
                    var = f"LMA_LOCAL_IMAGE_{name.upper()}"
                    out.append(
                        f"{prefix}{anchor}${{{var}:?run ./lma-local, which sets it from images.env}}"
                    )
                    seen.add(name)
                elif ref.startswith("*"):
                    out.append(line)
                elif ref in upstream_digests:
                    out.append(f"{prefix}{anchor}{ref}@{upstream_digests[ref]}")
                else:
                    raise ReleaseError(
                        f"the compose service {service!r} runs {ref}, which has no digest"
                    )
                continue
        out.append(line)
    missing = built - seen
    if missing:
        raise ReleaseError(f"no image line for {', '.join(sorted(missing))} in the compose file")
    return BUNDLE_COMPOSE_HEADER + "\n" + "\n".join(out).rstrip("\n") + "\n"


def images_env(
    *,
    version: str,
    commit: str,
    created: str,
    registry: str,
    single_repo: bool,
    asr_bundle: str,
    names: list,
    digests: dict | None,
    platforms: list[str],
) -> str:
    """The images a bundle runs. ./lma-local reads it: each image by digest, or,
    after `./lma-local load`, by the tag the archive carries."""
    lines = [
        "# The images this bundle runs (scripts/local/local_release.py). Do not edit:",
        "# a new release comes with ./lma-local update.",
        f"LMA_LOCAL_RELEASE_VERSION={version}",
        f"LMA_LOCAL_RELEASE_COMMIT={commit}",
        f"LMA_LOCAL_RELEASE_CREATED={created}",
        f"LMA_LOCAL_RELEASE_REGISTRY={registry}",
        f"LMA_LOCAL_RELEASE_LAYOUT={'single' if single_repo else 'per-image'}",
        f"LMA_LOCAL_RELEASE_PLATFORMS={','.join(platforms)}",
        f"LMA_LOCAL_RELEASE_ASR_BUNDLE={asr_bundle}",
        f'LMA_LOCAL_RELEASE_IMAGES="{" ".join(n.upper() for n in names)}"',
    ]
    for name in names:
        key = name.upper()
        lines.append(f"LMA_LOCAL_RELEASE_TAG_{key}={image_tag(name, version, single_repo)}")
        lines.append(f"LMA_LOCAL_RELEASE_DIGEST_{key}={(digests or {}).get(name, '')}")
    return "\n".join(lines) + "\n"


def check_no_secrets(name: str, text: str) -> None:
    """A shipped settings file may name a profile, never hold a credential."""
    for line in text.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if m and m.group(1) in SECRET_SETTINGS and m.group(2).strip().strip("'\""):
            raise ReleaseError(
                f"{name} sets {m.group(1)}: a bundle must not hold credentials or passwords"
            )


def scan_for_secrets(name: str, text: str) -> None:
    """Every file of a bundle: no credential setting with a value, no AWS key id."""
    check_no_secrets(name, text)
    if AWS_KEY_ID_RE.search(text):
        raise ReleaseError(f"{name} holds what looks like an AWS access key id")


def render(text: str, **values) -> str:
    for key, value in values.items():
        text = text.replace(f"@{key}@", value)
    return text


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_licenses(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for f in LICENSE_FILES:
        shutil.copy2(REPO / f, dest / f)
    for f in RELEASE_LICENSE_FILES:
        shutil.copy2(RELEASE_DIR / "licenses" / f, dest / f)


def dsc_files(text: str) -> dict:
    """{file name: SHA-256} of the files a Debian .dsc lists (Checksums-Sha256)."""
    files = {}
    in_list = False
    for line in text.splitlines():
        if line.startswith("Checksums-Sha256:"):
            in_list = True
        elif in_list and line.startswith(" "):
            digest, _size, name = line.split()
            files[name] = digest
        elif in_list:
            break
    return files


def check_ffmpeg_source(sources_dir: Path) -> None:
    """The transcriber's FFmpeg source package in sources_dir/FFMPEG_SOURCE_DIR:
    one .dsc and every file it lists, at the SHA-256 it gives, and no other file
    but SOURCE.txt. The .orig.tar.xz, its .orig.tar.xz.asc signature, the
    .debian.tar.xz and the .dsc must be named with their SHA-256s in that SOURCE.txt and in the SOURCE.txt of every transcriber
    image built (the ffmpeg-source.txt in each of its source lists, one per
    platform), so the source a bundle ships is the one each platform's FFmpeg
    was built from."""
    folder = sources_dir / FFMPEG_SOURCE_DIR
    found = {}
    for suffix in FFMPEG_SOURCE_SUFFIXES:
        matches = sorted(folder.glob(f"ffmpeg_*{suffix}")) if folder.is_dir() else []
        if len(matches) != 1:
            raise ReleaseError(
                f"the transcriber's FFmpeg source: expected one ffmpeg_*{suffix} in "
                f"{folder}, found {len(matches)}; build the release again"
            )
        found[matches[0].name] = sha256_file(matches[0])
    dsc = next(name for name in found if name.endswith(".dsc"))
    listed = dsc_files((folder / dsc).read_text())
    for name in found:
        if name != dsc and name not in listed:
            raise ReleaseError(f"{dsc} does not list {name}")
    for name, digest in listed.items():
        path = folder / name
        if not path.is_file() or sha256_file(path) != digest:
            raise ReleaseError(f"{path} is missing or does not have the SHA-256 {dsc} gives")
    extra = {p.name for p in folder.iterdir()} - set(listed) - {dsc, "SOURCE.txt"}
    if extra:
        raise ReleaseError(f"{folder} holds files the source package does not: {sorted(extra)}")
    # One source list per transcriber image built: sources/transcriber/<platform>/
    # from a push, sources/<arch>/transcriber/ from archives only.
    lists = sorted(
        p.parent
        for p in sources_dir.rglob("debian-packages.tsv")
        if "transcriber" in p.relative_to(sources_dir).parts
    )
    if not lists:
        raise ReleaseError(f"{sources_dir} holds no source list of a transcriber image")
    built = [d / "ffmpeg-source.txt" for d in lists]
    for listing in built:
        if not listing.is_file():
            raise ReleaseError(
                f"{listing} is missing: that transcriber image names no FFmpeg source"
            )
    for listing in (folder / "SOURCE.txt", *built):
        text = listing.read_text() if listing.is_file() else ""
        for file_name, digest in found.items():
            if file_name not in text or f"SHA-256 {digest}" not in text:
                raise ReleaseError(
                    f"{listing} does not name {file_name} with SHA-256 {digest}: the "
                    "FFmpeg source is not the one the transcriber was built from"
                )


def write_bundle(
    out_dir: Path,
    *,
    version: str,
    commit: str,
    created: str,
    registry: str,
    single_repo: bool,
    asr_bundle: str,
    names: list,
    digests: dict | None,
    upstream: dict,
    platforms: list[str],
    config_file: Path | None = None,
    archives: dict | None = None,
    sources_dir: Path | None = None,
    update_url_base: str | None = None,
) -> dict:
    """Write lma-local-<version>/ and its .tar.gz and .zip into out_dir, with
    SHA256SUMS and lma-local-latest.env. Returns the paths written."""
    name = f"lma-local-{version}"
    root = out_dir / name
    if root.exists():
        shutil.rmtree(root)
    (root / "compose").mkdir(parents=True)

    shutil.copy2(REPO / "lma-local", root / "lma-local")
    os.chmod(root / "lma-local", 0o755)
    (root / "compose" / "docker-compose.yml").write_text(
        bundle_compose((COMPOSE_DIR / "docker-compose.yml").read_text(), set(names), upstream)
    )
    for overlay in ("docker-compose.aws.yml", "docker-compose.transcribe.yml"):
        text = (COMPOSE_DIR / overlay).read_text()
        if re.search(r"^\s+build:", text, re.MULTILINE):
            raise ReleaseError(f"{overlay} builds an image; a bundle cannot")
        (root / "compose" / overlay).write_text(text)
    shutil.copy2(
        RELEASE_DIR / "docker-compose.bundle.yml",
        root / "compose" / "docker-compose.bundle.yml",
    )

    (root / "images.env").write_text(
        images_env(
            version=version,
            commit=commit,
            created=created,
            registry=registry,
            single_repo=single_repo,
            asr_bundle=asr_bundle,
            names=names,
            digests=digests,
            platforms=platforms,
        )
    )

    config_text = (config_file or RELEASE_DIR / "bundle" / "config.env").read_text()
    check_no_secrets(str(config_file or "config.env"), config_text)
    (root / "config.env").write_text(config_text)

    (root / "README.md").write_text(
        render(
            (RELEASE_DIR / "bundle" / "README.md").read_text(),
            VERSION=version,
            ASR_BUNDLE=asr_bundle,
        )
    )
    licenses = root / "licenses"
    copy_licenses(licenses)
    entry, models = asr_bundle_entry(asr_bundle, allow_restricted=True)
    (licenses / "ASR_MODELS.md").write_text(asr_models_notice(asr_bundle, entry, models))
    # Each image's source list (its Debian source packages and FFmpeg builds), per
    # platform, and the transcriber's FFmpeg source package, which
    # THIRD_PARTY_NOTICES.md names.
    if sources_dir is not None and "transcriber" in names:
        check_ffmpeg_source(sources_dir)
    if sources_dir and sources_dir.is_dir():
        for p in sorted(sources_dir.rglob("*")):
            if p.is_file():
                dest = licenses / "sources" / p.relative_to(sources_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)

    if archives:
        (root / "image-archives.sha256").write_text(
            "".join(
                f"{digest}  {rel}\n"
                for arch_archives in archives.values()
                for rel, digest in sorted(arch_archives.items())
            )
        )

    manifest = {
        "name": "lma-local",
        "version": version,
        "commit": commit,
        "created": created,
        "registry": registry,
        "layout": "single" if single_repo else "per-image",
        "platforms": platforms,
        "asrBundle": asr_bundle,
        "images": {
            n: {
                "repository": image_repository(registry, n, single_repo),
                "tag": image_tag(n, version, single_repo),
                "digest": (digests or {}).get(n),
                "license": IMAGE_LICENSE,
            }
            for n in names
        },
        "upstreamImages": {ref: digest for ref, digest in sorted(upstream.items())},
        "archives": archives or {},
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    # Every file of the bundle, so a user (or `update`) can check an unpacked copy.
    files = sorted(p for p in root.rglob("*") if p.is_file())
    for p in files:
        scan_for_secrets(p.relative_to(root).as_posix(), p.read_text(errors="ignore"))
    (root / "SHA256SUMS").write_text(
        "".join(f"{sha256_file(p)}  {p.relative_to(root).as_posix()}\n" for p in files)
    )

    tgz = out_dir / f"{name}.tar.gz"
    zipf = out_dir / f"{name}.zip"
    _write_tgz(root, tgz)
    _write_zip(root, zipf)
    sums = {tgz.name: sha256_file(tgz), zipf.name: sha256_file(zipf)}
    for arch_archives in (archives or {}).values():
        sums.update(arch_archives)
    (out_dir / "SHA256SUMS").write_text("".join(f"{d}  {n}\n" for n, d in sorted(sums.items())))
    latest = out_dir / "lma-local-latest.env"
    base = (update_url_base.rstrip("/") + "/") if update_url_base else ""
    latest.write_text(
        "# The newest LMA local deployment bundle, for ./lma-local update (LMA_LOCAL_UPDATE_URL).\n"
        f"LMA_LOCAL_BUNDLE_VERSION={version}\n"
        f"LMA_LOCAL_BUNDLE_URL={base}{tgz.name}\n"
        f"LMA_LOCAL_BUNDLE_SHA256={sums[tgz.name]}\n"
    )
    return {
        "dir": root,
        "tar.gz": tgz,
        "zip": zipf,
        "sums": out_dir / "SHA256SUMS",
        "latest": latest,
    }


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mode = 0o755 if info.isdir() or info.name.endswith("/lma-local") else 0o644
    return info


def _write_tgz(root: Path, dest: Path) -> None:
    with tarfile.open(dest, "w:gz") as tar:
        tar.add(root, arcname=root.name, filter=_tar_filter)


def _write_zip(root: Path, dest: Path) -> None:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(root.rglob("*")):
            arc = f"{root.name}/{p.relative_to(root).as_posix()}"
            info = zipfile.ZipInfo(arc + ("/" if p.is_dir() else ""))
            mode = 0o755 if p.is_dir() or p.name == "lma-local" else 0o644
            info.external_attr = ((0o040000 if p.is_dir() else 0o100000) | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, b"" if p.is_dir() else p.read_bytes())


# --- running a release --------------------------------------------------------


def git_commit(allow_dirty: bool) -> str:
    commit = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if dirty:
        if not allow_dirty:
            raise ReleaseError(
                "the working tree has uncommitted changes; commit them or pass --allow-dirty"
            )
        commit += "-dirty"
    return commit


def ensure_builder(name: str) -> None:
    """A docker-container builder: the default docker driver cannot build for
    two platforms or push a multi-platform image. Host networking lets it push
    to a registry on this machine's 127.0.0.1 (the CI's)."""
    probe = subprocess.run(
        ["docker", "buildx", "inspect", name],
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        subprocess.run(
            [
                "docker",
                "buildx",
                "create",
                "--name",
                name,
                "--driver",
                "docker-container",
                "--driver-opt",
                "network=host",
                "--bootstrap",
            ],
            check=True,
        )


def vp_components_module(code: str) -> str:
    """components.py with its oci_ecr imports replaced by stand-ins, as the
    stack's inliner replaces them (lib/lma_sdk/.../image_bootstrap/inline.py)."""
    begin, end = code.find(INLINE_BEGIN), code.find(INLINE_END)
    if begin < 0 or end < begin:
        raise ReleaseError(f"{VP_COMPONENTS_CODE} has no source-only import block to replace")
    return code[:begin] + OCI_ECR_STUBS + code[end + len(INLINE_END) :]


def vp_component_mounts(spec: dict) -> list[str]:
    """The directories the bundle mounts a volume at, one per component: the
    component's own path, or, for one per architecture (the browser, whose
    directory is named for its build), the parent those paths share."""
    mounts = []
    for component in spec["components"]:
        paths = {component["path"]} if "path" in component else set()
        paths |= {a["path"] for a in (component.get("architectures") or {}).values() if "path" in a}
        if len(paths) == 1:
            mount = paths.pop()
        else:
            parents = {p.rsplit("/", 1)[0] for p in paths}
            if len(parents) != 1:
                raise ReleaseError(f"{component['name']}: its paths have no common parent")
            mount = parents.pop()
        mounts.append("/" + mount.strip("/"))
    return mounts


def vp_notice_dockerfile(spec: dict) -> str:
    """The VP image's notice Dockerfile: the installer, and the mount points of
    its volumes owned by the image's user, so Docker gives new volumes that owner."""
    owner = spec["owner"]
    dirs = " ".join([*vp_component_mounts(spec), VP_COMPONENTS_STATE_IN_IMAGE])
    return (RELEASE_DIR / "Dockerfile.notice").read_text() + (
        "\n# The Virtual Participant's components are installed where it runs, by\n"
        "# ./lma-local up (local-deployment/release/vp/install_components.py).\n"
        f"COPY components/ {VP_COMPONENTS_DIR_IN_IMAGE}/\n"
        "USER root\n"
        f"RUN mkdir -p {dirs} \\\n"
        f"    && chown {owner['uid']}:{owner['gid']} {dirs} \\\n"
        f"    && chmod 0755 {dirs}\n"
        f"USER {owner['user']}\n"
    )


def stage_notice_contexts(root: Path, names, asr_bundle: str, allow_restricted: bool) -> None:
    """One build context per image: the notice Dockerfile and the licence
    files, and for the ASR image the attribution of its models."""
    if root.exists():
        shutil.rmtree(root)
    common = root / "common"
    common.mkdir(parents=True)
    shutil.copy2(RELEASE_DIR / "Dockerfile.sources", common / "Dockerfile.sources")
    shutil.copy2(RELEASE_DIR / "Dockerfile.ffmpeg-source", common / "Dockerfile.ffmpeg-source")
    for name in names:
        ctx = root / name
        ctx.mkdir()
        shutil.copy2(RELEASE_DIR / "Dockerfile.notice", ctx / "Dockerfile.notice")
        copy_licenses(ctx / "licenses")
        if name == "asr":
            entry, models = asr_bundle_entry(asr_bundle, allow_restricted)
            (ctx / "licenses" / "ASR_MODELS.md").write_text(
                asr_models_notice(asr_bundle, entry, models)
            )
        if name == "vp":
            spec = json.loads(VP_COMPONENTS_SPEC.read_text())
            (ctx / "Dockerfile.notice").write_text(vp_notice_dockerfile(spec))
            code = ctx / "components"
            code.mkdir()
            shutil.copy2(VP_COMPONENTS_SPEC, code / VP_COMPONENTS_SPEC.name)
            shutil.copy2(
                RELEASE_DIR / "vp" / "install_components.py", code / "install_components.py"
            )
            (code / "lma_vp_components.py").write_text(
                vp_components_module(VP_COMPONENTS_CODE.read_text())
            )


def buildx_version(text: str | None = None) -> tuple[int, int]:
    """buildx's version as (major, minor); (0, 0) when it cannot be read."""
    if text is None:
        text = subprocess.run(
            ["docker", "buildx", "version"], check=False, capture_output=True, text=True
        ).stdout
    m = re.search(r"\bv?(\d+)\.(\d+)\.\d+", text)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


#: buildx checks a bake file's paths outside the working directory from 0.17 on.
BAKE_FS_ENTITLEMENTS = (0, 17)


def bake_command(
    builder: str, bake_file: Path, meta_file: Path, out_dir: Path, version
) -> list[str]:
    """The bake command. The release's own output directory (its staged notice
    contexts, the source lists and the archives) is the one path outside the
    repository it reads and writes, so a buildx that checks paths is granted
    that directory and nothing else."""
    cmd = [
        "docker",
        "buildx",
        "bake",
        "--builder",
        builder,
        "-f",
        str(bake_file),
        "--metadata-file",
        str(meta_file),
        "--progress",
        "plain",
    ]
    if version >= BAKE_FS_ENTITLEMENTS:
        cmd += [f"--allow=fs.read={out_dir}", f"--allow=fs.write={out_dir}"]
    return cmd


def run_bake(builder: str, bake: dict, work: Path, label: str) -> dict:
    bake_file = work / f"bake-{label}.json"
    meta_file = work / f"metadata-{label}.json"
    bake_file.write_text(json.dumps(bake, indent=2))
    if meta_file.exists():
        meta_file.unlink()
    cmd = bake_command(builder, bake_file, meta_file, work.parent, buildx_version())
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=str(REPO))
    return json.loads(meta_file.read_text()) if meta_file.exists() else {}


def arch_of(platform: str) -> str:
    return platform.split("/", 1)[1].replace("/", "")


def release(args) -> int:
    version = check_version(args.version or (REPO / "VERSION").read_text().strip())
    registry = check_registry(args.registry)
    asr_bundle_entry(args.asr_bundle, args.allow_restricted_asr_bundle)
    asr_bundle = args.asr_bundle
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    for p in platforms:
        if p not in DEFAULT_PLATFORMS:
            raise ReleaseError(f"platform {p!r}: linux/amd64 and linux/arm64 are supported")
    if args.no_push and not args.archive:
        raise ReleaseError("--no-push needs --archive: there would be nothing to hand out")
    commit = git_commit(args.allow_dirty)
    # datetime.UTC needs Python 3.11; this runs on 3.9.
    created = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017
    out_dir = Path(args.out).resolve() / version
    work = out_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    builds, upstream_refs = compose_images(asr_bundle)
    names = list(builds)
    stage_notice_contexts(work / "notice", names, asr_bundle, args.allow_restricted_asr_bundle)
    common = {
        "registry": registry,
        "version": version,
        "commit": commit,
        "created": created,
        "asr_bundle": asr_bundle,
        "single_repo": args.single_repo,
        "notice_root": str(work / "notice"),
    }
    sources_dir = work / "sources"
    if args.dry_run:
        print(
            json.dumps(
                bake_definition(
                    builds,
                    platforms=platforms,
                    output="push",
                    attest=not args.no_attest,
                    **common,
                ),
                indent=2,
            )
        )
        return 0
    upstream = {ref: resolve_upstream_digest(ref) for ref in upstream_refs}
    ensure_builder(args.builder)
    if sources_dir.exists():
        shutil.rmtree(sources_dir)

    digests = None
    if not args.no_push:
        bake = bake_definition(
            builds,
            platforms=platforms,
            output="push",
            attest=not args.no_attest,
            sources_dir=str(sources_dir),
            ffmpeg_source_dir=str(sources_dir / FFMPEG_SOURCE_DIR),
            **common,
        )
        digests = digests_from_metadata(run_bake(args.builder, bake, work, "push"), names)

    archives = {}
    if args.archive:
        for i, platform in enumerate(platforms):
            arch = arch_of(platform)
            arch_dir = out_dir / f"images-{arch}"
            arch_dir.mkdir(parents=True, exist_ok=True)
            bake = bake_definition(
                builds,
                platforms=[platform],
                output="archive",
                archive_dir=str(arch_dir),
                sources_dir=str(sources_dir / arch) if args.no_push else None,
                # The source package is the same for every platform: written once.
                ffmpeg_source_dir=(
                    str(sources_dir / FFMPEG_SOURCE_DIR) if args.no_push and i == 0 else None
                ),
                **common,
            )
            run_bake(args.builder, bake, work, f"archive-{arch}")
            archives[arch] = {
                f"{arch_dir.name}/{n}.tar": sha256_file(arch_dir / f"{n}.tar") for n in names
            }

    images = {
        "version": version,
        "commit": commit,
        "created": created,
        "registry": registry,
        "singleRepo": args.single_repo,
        "asrBundle": asr_bundle,
        "platforms": platforms,
        "images": names,
        "digests": digests,
        "upstream": upstream,
        "archives": archives,
    }
    (out_dir / "images.json").write_text(json.dumps(images, indent=2) + "\n")
    paths = write_bundle(
        out_dir,
        version=version,
        commit=commit,
        created=created,
        registry=registry,
        single_repo=args.single_repo,
        asr_bundle=asr_bundle,
        names=names,
        digests=digests,
        upstream=upstream,
        platforms=platforms,
        config_file=Path(args.config) if args.config else None,
        archives=archives,
        sources_dir=sources_dir,
        update_url_base=args.update_url_base,
    )
    _report(paths, images)
    return 0


def bundle(args) -> int:
    images = json.loads(Path(args.images).read_text())
    # The bundle's launcher and compose file come from this checkout: they must be
    # the ones the images were built with.
    head = git_commit(allow_dirty=True).removesuffix("-dirty")
    if head != str(images["commit"]).removesuffix("-dirty") and not args.allow_other_commit:
        raise ReleaseError(
            f"this checkout is at {head}, the release was built from {images['commit']}: check out that "
            "commit, or pass --allow-other-commit"
        )
    out_dir = Path(args.out).resolve() if args.out else Path(args.images).resolve().parent
    paths = write_bundle(
        out_dir,
        version=check_version(images["version"]),
        commit=images["commit"],
        created=images["created"],
        registry=check_registry(images["registry"]),
        single_repo=bool(images.get("singleRepo")),
        asr_bundle=images["asrBundle"],
        names=images["images"],
        digests=images.get("digests"),
        upstream=images.get("upstream") or {},
        platforms=images["platforms"],
        config_file=Path(args.config) if args.config else None,
        archives=images.get("archives") or {},
        sources_dir=Path(args.images).resolve().parent / "work" / "sources",
        update_url_base=args.update_url_base,
    )
    _report(paths, images)
    return 0


def _report(paths: dict, images: dict) -> None:
    print()
    print(f"LMA local deployment {images['version']} ({images['commit']})")
    for name, digest in (images.get("digests") or {}).items():
        print(
            f"  {name:12} {image_repository(images['registry'], name, images.get('singleRepo'))}@{digest}"
        )
    for ref, digest in (images.get("upstream") or {}).items():
        print(f"  {'(upstream)':12} {ref}@{digest}")
    for arch, files in (images.get("archives") or {}).items():
        print(f"  archives ({arch}): {len(files)} in {paths['dir'].parent}/images-{arch}")
    print(f"  bundle:  {paths['tar.gz']}")
    print(f"           {paths['zip']}")
    print(f"  sums:    {paths['sums']}")
    print(f"  update:  {paths['latest']} (publish it at LMA_LOCAL_UPDATE_URL)")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        help="an IT config.env to ship in place of the template (no credentials)",
    )
    common.add_argument(
        "--update-url-base",
        help="where the bundles are published, for lma-local-latest.env",
    )

    r = sub.add_parser("release", parents=[common], help="build, push and bundle")
    r.add_argument(
        "--registry",
        required=True,
        help="a private registry and path, e.g. <account-id>.dkr.ecr.us-west-2.amazonaws.com/lma-local",
    )
    r.add_argument("--version", help="the release version (default: the VERSION file)")
    r.add_argument("--platforms", default=",".join(DEFAULT_PLATFORMS))
    r.add_argument(
        "--asr-bundle",
        default=DEFAULT_ASR_BUNDLE,
        help="the ASR model bundle (an id in catalog.json)",
    )
    r.add_argument(
        "--allow-restricted-asr-bundle",
        action="store_true",
        help="release an ASR bundle the catalog does not mark redistributable",
    )
    r.add_argument(
        "--single-repo",
        action="store_true",
        help="push every image to the one repository --registry names, tagged <image>-<version>",
    )
    r.add_argument(
        "--archive",
        action="store_true",
        help="also write per-architecture image archives for ./lma-local load",
    )
    r.add_argument("--no-push", action="store_true", help="with --archive: write the archives only")
    r.add_argument(
        "--no-attest",
        action="store_true",
        help="push without the provenance and SBOM attestations",
    )
    r.add_argument(
        "--builder",
        default=DEFAULT_BUILDER,
        help="the buildx builder (created if missing)",
    )
    r.add_argument("--out", default=str(REPO / "build" / "local-release"))
    r.add_argument(
        "--allow-dirty",
        action="store_true",
        help="release a working tree with uncommitted changes",
    )
    r.add_argument("--dry-run", action="store_true", help="print the bake file and stop")
    r.set_defaults(func=release)

    b = sub.add_parser(
        "bundle",
        parents=[common],
        help="write the bundle again from a release's images.json",
    )
    b.add_argument("--images", required=True)
    b.add_argument("--out")
    b.add_argument(
        "--allow-other-commit",
        action="store_true",
        help="write the bundle from a checkout at another commit than the release's",
    )
    b.set_defaults(func=bundle)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ReleaseError as e:
        print(f"local_release: {e}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as e:
        print(
            f"local_release: {' '.join(map(str, e.cmd))} failed ({e.returncode})",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
