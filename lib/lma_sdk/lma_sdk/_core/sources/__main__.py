# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Maintain third-party-sources.json and the notices rendered from it.

  python -m lma_sdk._core.sources check            # the offline checks CI runs
  python -m lma_sdk._core.sources notices          # rewrite every group's SOURCES.txt
  python -m lma_sdk._core.sources pin              # re-pin the archives (after a
                                                   #   Dockerfile change), then notices
  python -m lma_sdk._core.sources pin NAME NEW --like OLD
                                                   # add NAME at version NEW, copied
                                                   #   from its entry at OLD with the
                                                   #   version replaced in its URLs and
                                                   #   file names, downloaded and pinned
  python -m lma_sdk._core.sources collect DIR      # fetch and check every source into DIR
  python -m lma_sdk._core.sources scan LAYOUT DIGEST GROUP
                                                   # check one image of a local OCI layout

Run from the repository root (or pass --project-dir). A new version's entry is
downloaded and its SHA-256 recorded as found; check it against the publisher's
own checksum (nodejs.org's SHASUMS256.txt, PyPI's or npm's registry metadata,
``rpm -K`` on a source RPM) before committing.
"""

from __future__ import annotations

import argparse
import copy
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
    render_notice,
    stale_notices,
)

DEFAULT_CACHE = Path(".lma-publish", "sources")


def offline_problems(project_dir: Path) -> list:
    """What CI checks without the network: the spec, the notices, the archives' build
    scripts, and every lockfile's runtime packages under a copyleft licence."""
    spec = load_spec(project_dir)
    problems = [f"{p} is not what {SPEC_FILE} renders; run `python -m lma_sdk._core.sources notices`"
                for p in stale_notices(spec, project_dir)]
    for package in spec.packages:
        if package.is_archive:
            found = collect.generated_sha256(collect.generated_files(package, project_dir))
            if found != package.build_from["generatedSha256"]:
                problems.append(
                    f"{package.name} {package.version}: the build script generated from "
                    f"{package.build_from['dockerfile']} changed; run `python -m lma_sdk._core.sources pin`"
                )
    for relative, group in sorted(spec.lockfiles.items()):
        findings = {relative: detect.scan_lockfile(project_dir / relative)}
        complete = spec.groups[group].get("detectFrom") == "lockfile"
        problems += detect.check_group(spec, group, findings, complete)
    return problems


def write_notices(project_dir: Path) -> list:
    spec = load_spec(project_dir)
    written = []
    for group, path in notice_paths(spec, project_dir).items():
        text = render_notice(spec, group)
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
    return written


def _save(project_dir: Path, data: dict) -> None:
    text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
    parse_spec(text)
    (project_dir / SPEC_FILE).write_text(text, encoding="utf-8")


def pin(project_dir: Path, cache_dir: Path, name: str | None, version: str | None, like: str | None) -> None:
    path = project_dir / SPEC_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data["packages"]
    if name:
        old = next((e for e in entries if e["name"] == name and e["version"] == like), None)
        if old is None:
            raise SourcesError(f"{SPEC_FILE} has no {name} {like} to copy")
        if any(e["name"] == name and e["version"] == version for e in entries):
            raise SourcesError(f"{SPEC_FILE} already lists {name} {version}")
        new = json.loads(json.dumps(old).replace(like, version))
        for download in new["downloads"]:
            download["sha256"], download["size"] = "0" * 64, 0
        entries.insert(entries.index(old) + 1, new)
        targets = [new]
    else:
        targets = [e for e in entries if e.get("buildFrom")]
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

