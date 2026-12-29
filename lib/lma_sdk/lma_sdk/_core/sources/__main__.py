# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Maintain third-party-sources.json and the notices rendered from it.

  python -m lma_sdk._core.sources check            # the offline checks CI runs
  python -m lma_sdk._core.sources notices          # rewrite every group's notice
  python -m lma_sdk._core.sources pin              # fetch and pin every entry whose
                                                   #   sha256 is 64 zeros, and re-pin
                                                   #   the archives (after a change to
                                                   #   their Dockerfile stage), then notices
  python -m lma_sdk._core.sources pin NAME NEW --like OLD
                                                   # add NAME at version NEW (PyPI, npm,
                                                   #   Node.js and CPython entries), copied
                                                   #   from its entry at OLD
  python -m lma_sdk._core.sources collect DIR      # fetch and check every source into DIR
  python -m lma_sdk._core.sources scan LAYOUT DIGEST GROUP
                                                   # check one image of a local OCI layout

Run from the repository root (or pass --project-dir). ``pin NAME NEW --like OLD``
looks the new file up in the publisher's own index (PyPI's JSON API, the npm
registry, nodejs.org's SHASUMS256.txt), downloads it and stops if it differs from
the index's SHA-256 or SHA-512 integrity; python.org publishes no such index, so a
CPython tarball is checked by HTTPS alone. A source RPM or an archive (the ffmpeg
one) is added by hand: copy its entry, set the new file names and addresses with a
sha256 of 64 zeros, and run ``pin`` with no arguments. Review the copied ``where``
text before committing.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

from . import collect, detect
from .spec import (
    SPEC_FILE,
    SourcesError,
    load_spec,
    notice_paths,
    parse_spec,
    rendered,
    stale_licence_copies,
    stale_notices,
)

DEFAULT_CACHE = Path(".lma-publish", "sources")


def offline_problems(project_dir: Path) -> list:
    """What CI checks without the network: the spec, the notices, the licence files
    the Lambda images copy, the archives' build scripts, and every lockfile's runtime
    packages under a copyleft licence."""
    spec = load_spec(project_dir)
    problems = [f"{p} is not what {SPEC_FILE} renders; run `python -m lma_sdk._core.sources notices`"
                for p in stale_notices(spec, project_dir)]
    problems += stale_licence_copies(spec, project_dir)
    for package in spec.packages:
        if package.is_archive:
            found = collect.generated_sha256(collect.generated_files(package, project_dir))
            if found != package.build_from["generatedSha256"]:
                problems.append(
                    f"{package.name} {package.version}: the build script generated from "
                    f"{package.build_from['dockerfile']} changed; run `python -m lma_sdk._core.sources pin`"
                )
    problems += detect.check_listings(spec, project_dir)
    return problems


def write_notices(project_dir: Path) -> list:
    spec = load_spec(project_dir)
    written = []
    for group, path in notice_paths(spec, project_dir).items():
        text = rendered(spec, group, path)
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
    return written


def _save(project_dir: Path, data: dict) -> None:
    text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
    parse_spec(text)
    (project_dir / SPEC_FILE).write_text(text, encoding="utf-8")


def _get_json(url: str):
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / "document.json"
        collect.http_fetch(url, target)
        return json.loads(target.read_text(encoding="utf-8"))


def _nodejs_sha256(version: str, file_name: str) -> str:
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / "SHASUMS256.txt"
        collect.http_fetch(f"https://nodejs.org/dist/v{version}/SHASUMS256.txt", target)
        for line in target.read_text(encoding="utf-8").splitlines():
            digest, _, name = line.partition("  ")
            if name.strip() == file_name:
                return digest
    raise SourcesError(f"nodejs.org's SHASUMS256.txt for {version} does not list {file_name}")


def resolve_download(ecosystem: str, name: str, version: str) -> tuple:
    """``(file name, url, expected SHA-256 or '', expected SHA-512 integrity or '')`` of
    the source of ``name`` at ``version``, from the publisher's own index, for the
    ecosystems whose address can be derived; :class:`SourcesError` for the others."""
    if ecosystem == "pypi":
        document = _get_json(f"https://pypi.org/pypi/{name}/{version}/json")
        sdists = [u for u in document.get("urls") or [] if u.get("packagetype") == "sdist"]
        if not sdists:
            raise SourcesError(f"PyPI has no source distribution of {name} {version}")
        return sdists[0]["filename"], sdists[0]["url"], sdists[0]["digests"]["sha256"], ""
    if ecosystem == "npm":
        dist = _get_json(f"https://registry.npmjs.org/{name}/{version}")["dist"]
        return dist["tarball"].rsplit("/", 1)[-1], dist["tarball"], "", dist.get("integrity", "")
    if ecosystem == "nodejs":
        file_name = f"node-v{version}.tar.xz"
        return file_name, f"https://nodejs.org/dist/v{version}/{file_name}", _nodejs_sha256(version, file_name), ""
    if ecosystem == "python":
        file_name = f"Python-{version}.tar.xz"
        return file_name, f"https://www.python.org/ftp/python/{version}/{file_name}", "", ""
    raise SourcesError(
        f"pin cannot derive where a {ecosystem} source is: add the entry by hand (for a source RPM, "
        "`dnf download --source --url <name>-<version>` in an Amazon Linux 2023 container of the base "
        "image's release, and `rpm -K`; for a Debian source package, its files on snapshot.debian.org), "
        "with a zero sha256, then run `pin` with no arguments"
    )


def new_entry(old: dict, version: str) -> tuple:
    """The entry of ``old``'s package at ``version`` and the checks its download needs."""
    if old.get("buildFrom") or len(old["downloads"]) != 1:
        resolve_download("archive", old["name"], version)
    file_name, url, sha256, integrity = resolve_download(old["ecosystem"], old["name"], version)
    new = copy.deepcopy(old)
    new["version"] = version
    new["downloads"] = [{"name": file_name, "urls": [url], "sha256": "0" * 64, "size": 0}]
    for key in ("upstream", "description"):
        if new.get(key):
            new[key] = new[key].replace(old["version"], version)
    return new, sha256, integrity


def pin(project_dir: Path, cache_dir: Path, name: str | None, version: str | None, like: str | None) -> None:
    path = project_dir / SPEC_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data["packages"]
    expected: dict = {}
    if name:
        old = next((e for e in entries if e["name"] == name and e["version"] == like), None)
        if old is None:
            raise SourcesError(f"{SPEC_FILE} has no {name} {like} to copy")
        if any(e["name"] == name and e["version"] == version for e in entries):
            raise SourcesError(f"{SPEC_FILE} already lists {name} {version}")
        new, sha256, integrity = new_entry(old, version)
        expected[id(new["downloads"][0])] = (sha256, integrity)
        entries.insert(entries.index(old) + 1, new)
        targets = [new]
        if new.get("where"):
            print(f"check the `where` text of {name} {version}, copied from {like}", file=sys.stderr)
    else:
        targets = [e for e in entries if e.get("buildFrom") or any(d["sha256"] == "0" * 64 for d in e["downloads"])]
    with tempfile.TemporaryDirectory() as scratch:
        for entry in targets:
            for download in entry["downloads"]:
                if download["sha256"] == "0" * 64:
                    target = Path(scratch) / download["name"]
                    for url in download["urls"]:
                        try:
                            collect.http_fetch(url, target)
                            break
                        except SourcesError as error:
                            print(f"  {error}", file=sys.stderr)
                    else:
                        raise SourcesError(f"{download['name']}: no URL could be fetched")
                    download["sha256"] = collect.sha256_file(target)
                    download["size"] = target.stat().st_size
                    sha256, integrity = expected.get(id(download), ("", ""))
                    if sha256 and download["sha256"] != sha256:
                        raise SourcesError(f"{download['name']} has SHA-256 {download['sha256']}, its index says {sha256}")
                    if integrity:
                        algorithm, _, value = integrity.partition("-")
                        found = base64.b64encode(hashlib.new(algorithm, target.read_bytes()).digest()).decode()
                        if found != value:
                            raise SourcesError(f"{download['name']} does not have the registry's integrity {integrity}")
                    print(f"{download['name']}: {download['sha256']}"
                          f"{' (matches the publisher index)' if sha256 or integrity else ' (no index to check against)'}")
                    shutil.move(str(target), cache_dir / download["sha256"])
            if not entry.get("buildFrom"):
                entry["sha256"], entry["size"] = entry["downloads"][0]["sha256"], entry["downloads"][0]["size"]
                continue
            draft = copy.deepcopy(data)
            spec = parse_spec(json.dumps(draft))
            package = spec.package(entry["name"], entry["version"])
            built = collect.materialize(package, project_dir, cache_dir, check=False)
            entry["buildFrom"]["generatedSha256"] = collect.generated_sha256(
                collect.generated_files(package, project_dir)
            )
            entry["sha256"], entry["size"] = collect.sha256_file(built), built.stat().st_size
            print(f"{entry['name']} {entry['version']}: {entry['sha256']} ({entry['size']} bytes)")
    _save(project_dir, data)
    for written in write_notices(project_dir):
        print(f"wrote {written}")


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lma_sdk._core.sources", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project-dir", type=Path, default=Path.cwd())
    parser.add_argument("--cache-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("notices")
    p = sub.add_parser("pin")
    p.add_argument("name", nargs="?")
    p.add_argument("version", nargs="?")
    p.add_argument("--like")
    c = sub.add_parser("collect")
    c.add_argument("out", type=Path)
    s = sub.add_parser("scan")
    s.add_argument("layout", type=Path)
    s.add_argument("digest")
    s.add_argument("group")
    args = parser.parse_args(argv)
    project = args.project_dir.resolve()
    cache = (args.cache_dir or project / DEFAULT_CACHE).resolve()
    try:
        if args.command == "check":
            problems = offline_problems(project)
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1 if problems else 0
        if args.command == "notices":
            for written in write_notices(project):
                print(f"wrote {written}")
            return 0
        if args.command == "pin":
            if bool(args.name) != bool(args.version) or bool(args.name) != bool(args.like):
                parser.error("pin takes NAME VERSION --like OLD together, or nothing")
            cache.mkdir(parents=True, exist_ok=True)
            pin(project, cache, args.name, args.version, args.like)
            return 0
        if args.command == "collect":
            spec = load_spec(project)
            args.out.mkdir(parents=True, exist_ok=True)
            for package in spec.packages:
                path = collect.materialize(package, project, cache)
                shutil.copyfile(path, args.out / package.file_name)
                print(f"{package.file_name}  {package.sha256}  {path.stat().st_size}")
            return 0
        if args.command == "scan":
            spec = load_spec(project)
            found = {args.digest: detect.scan_image(args.layout, args.digest, spec)}
            for finding in sorted(set(found[args.digest]), key=lambda f: (f.name, f.version, f.path)):
                print(f"{finding.kind} {finding.name} {finding.version}  {finding.path}")
            problems = detect.check_group(spec, args.group, found, complete=True)
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1 if problems else 0
    except SourcesError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

