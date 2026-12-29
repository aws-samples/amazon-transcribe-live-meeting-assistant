# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Fetch, check, assemble and upload the sources the spec lists.

Every download is checked against the SHA-256 the spec pins before it is used, and
kept in a local cache named by that SHA-256, so a publish downloads each file once.
A package that is an ``archive`` (the transcriber's ffmpeg) is one tar file
of its downloads (Debian's source package: the ``.dsc`` and the three files it
lists) and two files generated from the repository: ``build.sh``, the build
the image's Dockerfile stage runs (its ``./configure`` flags included), and that
stage itself. The tar file is made byte for byte the same every time, so its
SHA-256 can be pinned too.

The release's files go to ``<prefix>/<version>/sources/<file>``, each once
(a file already there with the same SHA-256 is not uploaded again), and
``sources/SOURCES-MANIFEST.json`` lists them. A source that cannot be fetched, or
whose bytes differ from the pin, stops the publish.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import botocore.exceptions

from .spec import MANIFEST_NAME, SOURCES_DIR, Package, SourcesError, Spec

USER_AGENT = "lma-publish-sources"
TIMEOUT = 120
ATTEMPTS = 3
_CHUNK = 1 << 20

Fetch = Callable[[str, Path], None]


def http_fetch(url: str, dest: Path) -> None:
    """Download ``url`` to ``dest`` (retrying a few times)."""
    last: Exception | None = None
    for attempt in range(ATTEMPTS):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response, dest.open("wb") as out:  # nosec B310 - https only, checked by the spec
                shutil.copyfileobj(response, out, _CHUNK)
            return
        except (urllib.error.URLError, OSError) as error:
            last = error
            time.sleep(2 * (attempt + 1))
    raise SourcesError(f"{url}: {last}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_verified(name: str, urls, sha256: str, cache_dir: Path, fetch: Fetch = http_fetch) -> Path:
    """The cached file with ``sha256``, downloaded from the first of ``urls`` that has it."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / sha256
    if path.is_file() and sha256_file(path) == sha256:
        return path
    problems = []
    for url in urls:
        partial = cache_dir / f".{sha256}.part"
        try:
            fetch(url, partial)
        except SourcesError as error:
            problems.append(str(error))
            continue
        found = sha256_file(partial)
        if found == sha256:
            partial.replace(path)
            return path
        partial.unlink(missing_ok=True)
        problems.append(f"{url} has SHA-256 {found}, not {sha256}")
    raise SourcesError(f"the source {name} could not be fetched: " + "; ".join(problems))


# ── The ffmpeg archive ───────────────────────────────────────


def dockerfile_stage(text: str, stage: str) -> str:
    """The lines of the Dockerfile stage ``stage``, from its FROM to its last instruction."""
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if re.match(rf"^FROM\s+\S+\s+AS\s+{re.escape(stage)}\s*$", line, re.IGNORECASE)),
        None,
    )
    if start is None:
        raise SourcesError(f"the Dockerfile has no stage {stage!r}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].upper().startswith("FROM ")), len(lines))
    body = lines[start:end]
    while body and (not body[-1].strip() or body[-1].lstrip().startswith("#")):
        body.pop()
    return "\n".join(body) + "\n"


def _continued(stage: str, start: str) -> list:
    """The words of the shell command that starts with ``start``, up to its ``;``."""
    index = stage.find(start)
    if index < 0:
        raise SourcesError(f"the build stage has no {start.strip()!r}")
    words: list = []
    for line in stage[index + len(start) :].splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        done = line.rstrip("\\").rstrip().endswith(";")
        words += line.rstrip("\\").rstrip().rstrip(";").split()
        if done:
            return words
    raise SourcesError(f"the build stage's {start.strip()!r} command does not end")


def build_script(stage: str, dsc: str, directory: str) -> str:
    """``build.sh``: unpack the source package and build it as the stage does."""
    flags = _continued(stage, "./configure")
    tools = [w for w in _continued(stage, "apt-get -y install") if not w.startswith("-")]
    lines = [
        "#!/bin/sh",
        "# Builds the ffmpeg of LMA's WebSocket transcriber image",
        "# (/usr/local/bin/ffmpeg) from this source package, as the image's build does:",
        "# ffmpeg-build.Dockerfile, beside this script, is that build stage. Run it on",
        "# Debian 12 (bookworm) with these packages installed:",
        f"#   {' '.join(tools)}",
        "set -eu",
        'cd "$(dirname "$0")"',
        f"dpkg-source -x {dsc} {directory}",
        f"cd {directory}",
        "./configure \\",
        *[f"    {flag} \\" for flag in flags[:-1]],
        f"    {flags[-1]}",
        'make -j"$(nproc)"',
        "strip ffmpeg",
        'echo "built $(pwd)/ffmpeg"',
    ]
    return "\n".join(lines) + "\n"


def generated_files(package: Package, project_dir: Path) -> dict:
    """{name: bytes} of the files an archive package generates from the repository."""
    build = package.build_from or {}
    path = Path(project_dir) / build["dockerfile"]
    try:
        stage = dockerfile_stage(path.read_text(encoding="utf-8"), build["stage"])
    except OSError as error:
        raise SourcesError(f"{path} cannot be read: {error}") from None
    dsc = [d.name for d in package.downloads if d.name.endswith(".dsc")]
    if len(dsc) != 1:
        raise SourcesError(f"{package.name}: an archive of a Debian source package lists one .dsc")
    upstream = re.sub(r"^\d+:", "", package.version).rsplit("-", 1)[0]
    return {
        "build.sh": build_script(stage, dsc[0], f"{package.name}-{upstream}").encode(),
        f"{build['stage']}.Dockerfile": stage.encode(),
    }


def generated_sha256(files: dict) -> str:
    """One SHA-256 over the generated files' names and bytes (pinned as generatedSha256)."""
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + hashlib.sha256(files[name]).hexdigest().encode() + b"\n")
    return digest.hexdigest()


def _add(archive: tarfile.TarFile, name: str, data: bytes | None = None, path: Path | None = None,
         mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data) if data is not None else path.stat().st_size
    info.mode, info.mtime, info.uid, info.gid, info.uname, info.gname = mode, 0, 0, 0, "", ""
    if data is not None:
        archive.addfile(info, io.BytesIO(data))
    else:
        with path.open("rb") as handle:
            archive.addfile(info, handle)


def assemble_archive(package: Package, members: dict, generated: dict, dest: Path) -> Path:
    """Write ``package``'s tar file: one directory with the downloads and generated files."""
    top = package.file_name.rsplit("." + package.ext, 1)[0]
    with tarfile.open(dest, "w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo(top)
        info.type, info.mode, info.mtime, info.uname, info.gname = tarfile.DIRTYPE, 0o755, 0, "", ""
        archive.addfile(info)
        for name in sorted(set(members) | set(generated)):
            if name in members:
                _add(archive, f"{top}/{name}", path=members[name])
            else:
                _add(archive, f"{top}/{name}", data=generated[name],
                     mode=0o755 if name.endswith(".sh") else 0o644)
    return dest


def materialize(package: Package, project_dir: Path, cache_dir: Path, fetch: Fetch = http_fetch,
                check: bool = True) -> Path:
    """The local file of ``package``'s source, checked against its pinned SHA-256."""
    members = {
        d.name: fetch_verified(f"{package.name} {package.version} ({d.name})", d.urls, d.sha256, cache_dir, fetch)
        for d in package.downloads
    }
    if not package.is_archive:
        return members[package.downloads[0].name]
    generated = generated_files(package, project_dir)
    found = generated_sha256(generated)
    if check and found != package.build_from["generatedSha256"]:
        raise SourcesError(
            f"{package.name} {package.version}: the build script generated from "
            f"{package.build_from['dockerfile']} changed (generatedSha256 {found}); run "
            "`python -m lma_sdk._core.sources pin` and commit the spec and notices"
        )
    inputs = hashlib.sha256((found + "".join(d.sha256 for d in package.downloads)).encode()).hexdigest()
    path = cache_dir / f"{package.file_name}.{inputs[:16]}.tar"
    if not path.is_file():
        assemble_archive(package, members, generated, cache_dir / ".archive.part").replace(path)
    if check:
        digest = sha256_file(path)
        if digest != package.sha256:
            raise SourcesError(
                f"{package.name} {package.version}: the assembled {package.file_name} has SHA-256 "
                f"{digest}, not the pinned {package.sha256}"
            )
    return path


# ── The release's sources/ ───────────────────────────────────


def manifest(spec: Spec, lma_version: str, files: dict) -> dict:
    """SOURCES-MANIFEST.json: each package, its licence, groups, file and SHA-256."""
    return {
        "schemaVersion": 1,
        "lmaVersion": lma_version,
        "specSha256": spec.sha256,
        "packages": [
            {
                "name": p.name,
                "version": p.version,
                "ecosystem": p.ecosystem,
                "licence": p.licence,
                "images": [{"group": g, "title": spec.groups[g]["title"]} for g in p.groups],
                "files": [{"path": f"{SOURCES_DIR}/{p.file_name}", "sha256": p.sha256, "size": files[p.key]}],
                "origin": [{"name": d.name, "urls": list(d.urls), "sha256": d.sha256} for d in p.downloads],
                "upstream": p.upstream,
                "description": p.description,
            }
            for p in sorted(spec.packages, key=lambda p: (p.name.lower(), p.version))
        ],
    }


def collect(spec: Spec, project_dir: Path, cache_dir: Path, fetch: Fetch = http_fetch) -> dict:
    """{package key: local path} of every package's source, each checked."""
    return {p.key: materialize(p, Path(project_dir), Path(cache_dir), fetch) for p in spec.packages}


def _remote_sha256(s3, bucket: str, key: str) -> str | None:
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except botocore.exceptions.ClientError as error:  # a missing object is the usual case
        code = str(error.response.get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise SourcesError(f"s3://{bucket}/{key} cannot be read: {error}") from None
    return (head.get("Metadata") or {}).get("sha256")


def publish_sources(
    s3,
    bucket: str,
    prefix_and_version: str,
    spec: Spec,
    project_dir: Path,
    cache_dir: Path,
    lma_version: str,
    fetch: Fetch = http_fetch,
    log: Callable[[str], None] = lambda _line: None,
) -> dict:
    """Upload every package's source and the manifest; the manifest written.

    Each file is uploaded once, under its name, with its SHA-256 as object metadata;
    a file the prefix already holds with that SHA-256 is left as it is.
    """
    paths = collect(spec, project_dir, cache_dir, fetch)
    sizes = {}
    uploaded = 0
    total = 0
    for package in spec.packages:
        path = paths[package.key]
        sizes[package.key] = path.stat().st_size
        total += sizes[package.key]
        key = f"{prefix_and_version}/{SOURCES_DIR}/{package.file_name}"
        if _remote_sha256(s3, bucket, key) == package.sha256:
            continue
        s3.upload_file(str(path), bucket, key, ExtraArgs={"Metadata": {"sha256": package.sha256}})
        uploaded += sizes[package.key]
    document = manifest(spec, lma_version, sizes)
    body = (json.dumps(document, indent=1, sort_keys=False) + "\n").encode()
    s3.put_object(
        Bucket=bucket,
        Key=f"{prefix_and_version}/{SOURCES_DIR}/{MANIFEST_NAME}",
        Body=body,
        ContentType="application/json",
        Metadata={"sha256": hashlib.sha256(body).hexdigest()},
    )
    log(
        f"sources: {len(spec.packages)} packages, {total / 1e6:.1f} MB, "
        f"{uploaded / 1e6:.1f} MB uploaded to s3://{bucket}/{prefix_and_version}/{SOURCES_DIR}/"
    )
    return document
