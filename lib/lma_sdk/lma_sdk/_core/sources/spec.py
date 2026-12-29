# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The checked-in spec of the sources a release ships, and the notices rendered from it.

``third-party-sources.json`` at the repository root lists:

* ``groups``: the artifacts that carry the components (an image, the Lambda
  functions, the web UI), each with the notice file rendered for it, if any;
* ``lockfiles``: the npm lockfiles whose runtime packages are checked, and the
  group each one ships in;
* ``detectors``: how a component and its version are found in an image;
* ``notShipped``: packages (npm, PyPI, or a detector's ecosystem such as
  ``amazonlinux``) that the check skips, each with the reason: its code is not part
  of what LMA ships, or its licence asks for no source;
* ``packages``: every component, at one exact version, with its licence, the groups
  it is in, the file the release publishes (``<file name>-<version>.<ext>``, its
  SHA-256 and size) and where that file comes from: one upstream download, or, for
  an ``archive``, several downloads plus files generated from the repository (the
  build script), put together into one tar file. A package may also list
  ``licenceFiles``: the licence texts every image of its groups that holds it must
  carry, each at its path in the image with its SHA-256, and, for one LMA adds to
  the image itself, the checked-in ``copy`` it is made from.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

SPEC_FILE = "third-party-sources.json"
SCHEMA_VERSION = 1
#: Where the release's sources are, relative to ``<prefix>/<version>/``.
SOURCES_DIR = "sources"
MANIFEST_NAME = "SOURCES-MANIFEST.json"
NOTICE_NAME = "SOURCES.txt"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
#: Licences whose terms ask for the source to be available (MPL, EPL, GPL, LGPL, ...).
COPYLEFT = re.compile(
    r"\b(?:A?GPL|LGPL|MPL|EPL|CDDL|EUPL|OSL|CPL|SSPL)\b|General Public Licen[cs]e|"
    r"Mozilla Public Licen[cs]e|Eclipse Public Licen[cs]e",
    re.IGNORECASE,
)


class SourcesError(Exception):
    """The spec is malformed, or a component's source is missing or differs."""


@dataclass(frozen=True)
class Download:
    """One upstream file: where it can be fetched (tried in order) and its SHA-256."""

    name: str
    urls: tuple
    sha256: str
    size: int


@dataclass(frozen=True)
class LicenceFile:
    """A licence text an image that holds the package carries."""

    #: Its path in the image, without the leading ``/``.
    path: str
    sha256: str
    #: Where its bytes come from (the file in the source package).
    origin: str
    #: The checked-in file, relative to the repository, that the image build copies
    #: to ``path``; empty for a file the base image already has.
    copy: str = ""


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    ecosystem: str
    licence: str
    groups: tuple
    ext: str
    sha256: str
    size: int
    downloads: tuple
    #: For an archive: the Dockerfile and stage its build script is generated from,
    #: and the SHA-256 of the generated files (checked without downloading anything).
    build_from: dict | None = None
    where: dict = field(default_factory=dict)
    upstream: str = ""
    description: str = ""
    licence_files: tuple = ()

    @property
    def is_archive(self) -> bool:
        return self.build_from is not None

    @property
    def file_name(self) -> str:
        return file_name(self.name, self.version, self.ext)

    @property
    def key(self) -> tuple:
        return (self.name, self.version)


@dataclass(frozen=True)
class Detector:
    path: re.Pattern
    content: re.Pattern | None
    name: str
    max_size: int
    normalize: str
    ecosystem: str


@dataclass
class Spec:
    groups: dict
    lockfiles: dict
    detectors: list
    not_shipped: list
    packages: list
    release_location: str
    text: str = ""

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def package(self, name: str, version: str) -> Package | None:
        for package in self.packages:
            if package.name == name and package.version == version:
                return package
        return None

    def for_group(self, group: str) -> list:
        return [p for p in self.packages if group in p.groups]

    def skipped(self, ecosystem: str, name: str) -> str:
        """The reason the spec gives for not shipping the source of ``name``, or ''."""
        for entry in self.not_shipped:
            if entry["ecosystem"] == ecosystem and fnmatch.fnmatchcase(name, entry["name"]):
                return entry["reason"]
        return ""


def file_name(name: str, version: str, ext: str) -> str:
    """``<name>-<version>.<ext>``, with characters that need quoting in a URL replaced.

    An npm scope's ``@`` and ``/`` become ``-`` (``@novnc/novnc`` is
    ``novnc-novnc``), a Debian epoch (``7:``) is dropped, and any other character
    but letters, digits, ``.``, ``_`` and ``-`` (such as Debian's ``+``, which S3
    reads as a space in a URL) becomes ``_``. The exact version is in the manifest.
    """
    base = _SAFE.sub("-", name.lstrip("@")).strip("-")
    version = re.sub(r"^\d+:", "", version)
    return f"{base}-{_SAFE.sub('_', version)}.{ext}"


def normalize_version(version: str, how: str) -> str:
    if how == "pep440":
        # pip's vendored certifi says 2024.08.30; PyPI's release is 2024.8.30.
        return ".".join(str(int(p)) if p.isdigit() else p for p in version.split("."))
    return version


def _need(entry: dict, key: str, where: str):
    if key not in entry:
        raise SourcesError(f"{where}: missing {key!r}")
    return entry[key]


def _download(entry: dict, where: str) -> Download:
    sha = str(_need(entry, "sha256", where))
    if not _SHA256.match(sha):
        raise SourcesError(f"{where}: sha256 {sha!r} is not a SHA-256")
    urls = tuple(_need(entry, "urls", where))
    if not urls or not all(isinstance(u, str) and u.startswith("https://") for u in urls):
        raise SourcesError(f"{where}: urls must be one or more https:// addresses")
    return Download(str(_need(entry, "name", where)), urls, sha, int(_need(entry, "size", where)))


def _licence_file(entry: dict, where: str) -> LicenceFile:
    path = str(_need(entry, "path", where))
    copy = str(entry.get("copy", ""))
    sha = str(_need(entry, "sha256", where))
    if not _SHA256.match(sha):
        raise SourcesError(f"{where}: sha256 {sha!r} is not a SHA-256")
    for name, value in (("path", path), ("copy", copy)):
        if value.startswith("/") or ".." in Path(value).parts:
            raise SourcesError(f"{where}: {name} {value!r} must be a relative path without '..'")
    return LicenceFile(path, sha, str(_need(entry, "from", where)), copy)


def parse_spec(text: str) -> Spec:
    """The spec in ``text``, checked; :class:`SourcesError` if it is malformed."""
    try:
        data = json.loads(text)
    except ValueError as error:
        raise SourcesError(f"{SPEC_FILE} is not JSON: {error}") from None
    if data.get("schemaVersion") != SCHEMA_VERSION:
        raise SourcesError(f"{SPEC_FILE}: schemaVersion must be {SCHEMA_VERSION}")
    groups = dict(_need(data, "groups", SPEC_FILE))
    for key, group in groups.items():
        _need(group, "title", f"group {key}")
    lockfiles = dict(data.get("lockfiles") or {})
    for path, group in lockfiles.items():
        if group not in groups:
            raise SourcesError(f"lockfile {path}: unknown group {group!r}")
    detectors = []
    for index, entry in enumerate(_need(data, "detectors", SPEC_FILE)):
        where = f"detector {index}"
        try:
            path = re.compile(_need(entry, "path", where))
            content = re.compile(entry["content"].encode()) if entry.get("content") else None
        except re.error as error:
            raise SourcesError(f"{where}: {error}") from None
        pattern = content or path
        if "version" not in pattern.groupindex:
            raise SourcesError(f"{where}: the path or content pattern needs a (?P<version>...) group")
        if not entry.get("name") and "name" not in pattern.groupindex:
            raise SourcesError(f"{where}: needs a name, or a (?P<name>...) group")
        detectors.append(
            Detector(path, content, entry.get("name", ""), int(entry.get("maxSize", 1 << 20)),
                     entry.get("normalize", ""), str(_need(entry, "ecosystem", where)))
        )
    not_shipped = list(data.get("notShipped") or [])
    for entry in not_shipped:
        for key in ("ecosystem", "name", "reason"):
            _need(entry, key, "notShipped entry")
        if len(entry["reason"].split()) < 6:
            raise SourcesError(f"notShipped {entry['name']}: give the reason in a sentence")
    packages: list = []
    seen: set = set()
    names: dict = {}
    for entry in _need(data, "packages", SPEC_FILE):
        where = f"package {entry.get('name')} {entry.get('version')}"
        package_groups = tuple(_need(entry, "groups", where))
        unknown = [g for g in package_groups if g not in groups]
        if not package_groups or unknown:
            raise SourcesError(f"{where}: groups must name groups of the spec (unknown: {unknown})")
        sha = str(_need(entry, "sha256", where))
        if not _SHA256.match(sha):
            raise SourcesError(f"{where}: sha256 {sha!r} is not a SHA-256")
        downloads = tuple(_download(d, where) for d in _need(entry, "downloads", where))
        build_from = entry.get("buildFrom")
        if build_from is None:
            if len(downloads) != 1 or downloads[0].sha256 != sha:
                raise SourcesError(
                    f"{where}: a package that is not an archive is one download, with the package's sha256"
                )
        else:
            for key in ("dockerfile", "stage", "generatedSha256"):
                _need(build_from, key, f"{where} buildFrom")
        package = Package(
            name=str(_need(entry, "name", where)),
            version=str(_need(entry, "version", where)),
            ecosystem=str(_need(entry, "ecosystem", where)),
            licence=str(_need(entry, "licence", where)),
            groups=package_groups,
            ext=str(_need(entry, "ext", where)),
            sha256=sha,
            size=int(_need(entry, "size", where)),
            downloads=downloads,
            build_from=build_from,
            where=dict(entry.get("where") or {}),
            upstream=str(entry.get("upstream", "")),
            description=str(entry.get("description", "")),
            licence_files=tuple(
                _licence_file(f, f"{where} licenceFiles") for f in entry.get("licenceFiles") or ()
            ),
        )
        if package.key in seen:
            raise SourcesError(f"{where}: listed twice; list the groups of one entry instead")
        seen.add(package.key)
        if package.file_name in names:
            raise SourcesError(f"{where}: its file name {package.file_name} is also {names[package.file_name]}'s")
        names[package.file_name] = where
        packages.append(package)
    return Spec(
        groups=groups,
        lockfiles=lockfiles,
        detectors=detectors,
        not_shipped=not_shipped,
        packages=packages,
        release_location=str(_need(data, "releaseLocation", SPEC_FILE)).rstrip("/"),
        text=text,
    )


def load_spec(project_dir: str | Path) -> Spec:
    path = Path(project_dir) / SPEC_FILE
    try:
        return parse_spec(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise SourcesError(f"{path} cannot be read: {error}") from None


# ── Notices ──────────────────────────────────────────────────

_INTRO = """\
Source code of the third-party components in {title}
that no distribution's package manager installed

LMA publishes the complete corresponding source code of each component below
with every release, beside the release's templates, at

  <release location>/<LMA version>/{sources}/<file>

For the releases AWS publishes, <release location> is
{release}
(the release buckets of the other AWS Regions hold the same files under the same
path). For a copy you published yourself with `lma publish`, it is
https://s3.<Region>.amazonaws.com/<bucket>/<prefix>. <LMA version> is the version
of LMA you deployed. {sources}/{manifest} there lists every file with its
version, licence and SHA-256. A release's {sources}/ files are kept indefinitely,
with the release's other files.

Components installed by Debian's or Amazon Linux's package manager are not listed
here: their source is the distribution's own source package for the installed
version (see DEBIAN-SOURCES.txt, where the image has one).
"""


def render_notice(spec: Spec, group: str) -> str:
    """The ``SOURCES.txt`` notice of ``group``: each of its components, file and SHA-256."""
    info = spec.groups[group]
    text = _INTRO.format(
        title=info["title"],
        sources=SOURCES_DIR,
        manifest=MANIFEST_NAME,
        release=spec.release_location,
    )
    for package in sorted(spec.for_group(group), key=lambda p: (p.name.lower(), p.version)):
        text += f"\n  {package.name} {package.version}\n    licence: {package.licence}\n"
        if package.where.get(group):
            text += f"    in this {info.get('noun', 'artifact')}: {package.where[group]}\n"
        if package.description:
            text += f"    source: {package.description}\n"
        text += f"    file: {SOURCES_DIR}/{package.file_name}\n    SHA-256 {package.sha256}\n"
        if package.upstream:
            text += f"    upstream: {package.upstream}\n"
    return text


def render_notice_json(spec: Spec, group: str) -> str:
    """The notice of a group whose notice is a ``.json`` file (the web UI's): the data
    its own notice generator writes into the bundle's THIRD-PARTY-LICENSES.txt."""
    document = {
        "_comment": f"Generated from {SPEC_FILE} by `python -m lma_sdk._core.sources notices`; do not edit.",
        "releaseLocation": spec.release_location,
        "sourcesDir": SOURCES_DIR,
        "manifest": MANIFEST_NAME,
        "packages": [
            {"name": p.name, "version": p.version, "file": p.file_name, "sha256": p.sha256, "licence": p.licence}
            for p in sorted(spec.for_group(group), key=lambda p: (p.name.lower(), p.version))
        ],
    }
    return json.dumps(document, indent=1) + "\n"


def rendered(spec: Spec, group: str, path: Path) -> str:
    """The text of ``group``'s notice at ``path``: JSON data or a SOURCES.txt."""
    return render_notice_json(spec, group) if path.suffix == ".json" else render_notice(spec, group)


def notice_paths(spec: Spec, project_dir: str | Path) -> dict:
    """{group: path} of every checked-in notice the spec names."""
    return {
        group: Path(project_dir) / info["notice"]
        for group, info in spec.groups.items()
        if info.get("notice")
    }


def stale_licence_copies(spec: Spec, project_dir: str | Path) -> list:
    """Problems with the checked-in licence files the spec's packages copy into images."""
    problems = []
    for package in spec.packages:
        for item in package.licence_files:
            if not item.copy:
                continue
            path = Path(project_dir) / item.copy
            if not path.is_file():
                problems.append(f"{package.name} {package.version}: {item.copy} is missing")
            elif hashlib.sha256(path.read_bytes()).hexdigest() != item.sha256:
                problems.append(
                    f"{package.name} {package.version}: {item.copy} does not have the SHA-256 "
                    f"{SPEC_FILE} pins for /{item.path}"
                )
    return problems


def stale_notices(spec: Spec, project_dir: str | Path) -> list:
    """The checked-in notices that differ from what the spec renders."""
    return [
        path
        for group, path in notice_paths(spec, project_dir).items()
        if not path.is_file() or path.read_text(encoding="utf-8") != rendered(spec, group, path)
    ]
