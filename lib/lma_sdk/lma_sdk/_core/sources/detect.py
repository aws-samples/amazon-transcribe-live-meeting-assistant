# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Find, in what a publish ships, every component whose source the release must carry.

Three kinds of finding, each a component name and an exact version:

* a **detector** of the spec matched an entry of an image layer (or of a zip): its
  path, and optionally its content, name the component and version. This is how
  binaries that no package database records are found (Node.js by the headers URL
  compiled into it, CPython by ``patchlevel.h``, the ffmpeg LMA builds, by its
  ``SOURCE.txt``, the Amazon Linux libraries in ``/var/lang`` by their ELF package
  notes, pip's vendored certifi by its ``__version__``);
* a PyPI distribution (``*.dist-info/METADATA``) or an npm package
  (``node_modules/**/package.json``) under one of the spec's ``licenceScan`` paths
  whose licence is MPL, EPL, GPL, LGPL or similar (:data:`.spec.COPYLEFT`);
* a runtime (not development) package of an npm lockfile with such a licence;
* a licence file a package of the spec names (``licenceFiles``): its path and
  SHA-256 (kind ``licence-file``).

Every entry of every layer is read, including files a later layer deletes, because
their bytes are still in the published blob. The findings of a layer are recorded
under ``<layout>/scans/`` by layer digest and the spec's detectors, so a layer that
many images share (a base image) is read once.

:func:`check_group` then compares the findings of a group (the images of one kind,
or a lockfile) with the spec: every finding needs a package of that name and
version listed for the group, unless ``notShipped`` gives a reason for a licence
finding; and, when every artifact of the group was read, every package the spec
lists for the group must have been found, so the notices never name what is not
there. And an image that holds a package must hold each of the package's
``licenceFiles``, with the pinned SHA-256.
"""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import image_scan
from .spec import COPYLEFT, Spec, normalize_version

#: Bumped when what a layer scan records changes, so older records are not reused.
SCAN_VERSION = 2
LICENCE_FILE = "licence-file"
_SMALL = 1 << 20


@dataclass(frozen=True)
class Finding:
    name: str
    version: str
    path: str
    #: The ecosystem: a detector's (nodejs, python, amazonlinux, ...), or pypi or npm
    #: for a package found by its licence.
    kind: str
    licence: str = ""
    #: For a licence file: the SHA-256 of its bytes.
    sha256: str = ""


def _licence_paths(spec: Spec) -> dict:
    """{path in the image: [package]} of every licence file the spec names."""
    paths: dict = {}
    for package in spec.packages:
        for item in package.licence_files:
            paths.setdefault(item.path, []).append(package)
    return paths


def _scan_config(spec: Spec) -> dict:
    data = json.loads(spec.text)
    return {
        "detectors": data.get("detectors"),
        "licenceScan": data.get("licenceScan"),
        "licenceFiles": sorted(_licence_paths(spec)),
        "v": SCAN_VERSION,
    }


def _metadata_fields(text: str) -> tuple:
    name = version = ""
    licences = []
    for line in text.split("\n\n", 1)[0].splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        if key == "Name":
            name = value
        elif key == "Version":
            version = value
        elif key in ("License", "License-Expression") and value and value != "UNKNOWN":
            licences.append(value.splitlines()[0][:200])
        elif key == "Classifier" and value.startswith("License ::"):
            licences.append(value)
    return name, version, " ; ".join(licences)


def _npm_licence(document: dict) -> str:
    licence = document.get("license") or document.get("licenses") or ""
    if isinstance(licence, dict):
        licence = licence.get("type", "")
    if isinstance(licence, list):
        licence = " OR ".join(str(x.get("type", x) if isinstance(x, dict) else x) for x in licence)
    return str(licence)


class Scanner:
    """Applies the spec's detectors and licence scan to file paths and contents."""

    def __init__(self, spec: Spec) -> None:
        self.spec = spec
        scan = json.loads(spec.text).get("licenceScan") or {}
        self.pypi = re.compile(scan["pypi"]) if scan.get("pypi") else None
        self.npm = re.compile(scan["npm"]) if scan.get("npm") else None
        self.exclude = re.compile(scan["exclude"]) if scan.get("exclude") else None
        self.licence_files = _licence_paths(spec)

    def wants(self, path: str, size: int) -> bool:
        """Whether the entry at ``path`` must be read."""
        if path in self.licence_files:
            return True
        for detector in self.spec.detectors:
            if detector.path.search(path) and (detector.content is None or size <= detector.max_size):
                return True
        if self.exclude and self.exclude.search(path):
            return False
        return size <= _SMALL and bool(
            (self.pypi and self.pypi.search(path)) or (self.npm and self.npm.search(path))
        )

    def findings(self, path: str, read) -> list:
        """The findings of the entry at ``path``; ``read()`` returns its bytes."""
        found: list = []
        data: bytes | None = None
        for package in self.licence_files.get(path, ()):
            data = read() if data is None else data
            found.append(
                Finding(package.name, package.version, path, LICENCE_FILE, sha256=hashlib.sha256(data).hexdigest())
            )
        for detector in self.spec.detectors:
            match = detector.path.search(path)
            if not match:
                continue
            if detector.content is not None:
                data = read() if data is None else data
                match = detector.content.search(data)
                if not match:
                    continue
            groups = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in match.groupdict().items()}
            name = detector.name or groups["name"]
            found.append(
                Finding(name, normalize_version(groups["version"], detector.normalize), path, detector.ecosystem)
            )
        if self.exclude and self.exclude.search(path):
            return found
        if self.pypi and self.pypi.search(path):
            data = read() if data is None else data
            name, version, licence = _metadata_fields(data.decode("utf-8", "replace"))
            if name and COPYLEFT.search(licence):
                found.append(Finding(name.lower().replace("_", "-"), version, path, "pypi", licence))
        elif self.npm and self.npm.search(path):
            data = read() if data is None else data
            try:
                document = json.loads(data)
            except ValueError:
                return found
            licence = _npm_licence(document) if isinstance(document, dict) else ""
            if isinstance(document, dict) and document.get("name") and COPYLEFT.search(licence):
                found.append(Finding(document["name"], str(document.get("version", "")), path, "npm", licence))
        return found


def scan_layer(layout: Path, layer: str, scanner: Scanner) -> list:
    """The findings of one layer blob."""
    found: list = []
    try:
        with tarfile.open(image_scan._blob(layout, layer), mode="r|*") as archive:
            for member in archive:
                if not member.isreg():
                    continue
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                name = name.strip("/")
                if not scanner.wants(name, member.size):
                    continue
                handle = archive.extractfile(member)
                found += scanner.findings(name, lambda h=handle: h.read())
    except (tarfile.TarError, OSError) as error:
        raise image_scan.ImageScanError(f"layer {layer} cannot be read: {error}") from None
    return found


def scan_image(layout: Path, digest: str, spec: Spec, cache_dir: Path | None = None) -> list:
    """The findings of every layer of the image ``digest`` in the OCI layout."""
    scanner = Scanner(spec)
    config = hashlib.sha256(json.dumps(_scan_config(spec), sort_keys=True).encode()).hexdigest()[:16]
    found: list = []
    for layer in dict.fromkeys(image_scan.image_layers(Path(layout), digest)):
        marker = cache_dir / f"sources-{layer.split(':')[-1]}-{config}.json" if cache_dir else None
        if marker and marker.is_file():
            found += [Finding(**f) for f in json.loads(marker.read_text(encoding="utf-8"))]
            continue
        layer_found = scan_layer(Path(layout), layer, scanner)
        if marker:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps([asdict(f) for f in layer_found]), encoding="utf-8")
        found += layer_found
    return found


def scan_zip(path: Path, spec: Spec, root: str = "var/task") -> list:
    """The findings of a Lambda zip, read as if unpacked at ``/<root>``."""
    scanner = Scanner(spec)
    found: list = []
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = f"{root}/{info.filename}".strip("/")
            if scanner.wants(name, info.file_size):
                found += scanner.findings(name, lambda i=info: archive.read(i))
    return found


def scan_lockfile(path: Path) -> list:
    """The runtime packages of an npm lockfile whose licence is copyleft."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    found: list = []
    for key, entry in (data.get("packages") or {}).items():
        if not key or entry.get("dev") or entry.get("devOptional") or entry.get("link"):
            continue
        licence = _npm_licence(entry)
        if COPYLEFT.search(licence):
            name = entry.get("name") or key.rsplit("node_modules/", 1)[-1]
            found.append(Finding(name, str(entry.get("version", "")), f"{path.name}:{key}", "npm", licence))
    return found


def scan_vendored(path: Path) -> list:
    """The entries of a list of vendored files (the web UI's ``notices/vendored.json``:
    name, version, license) whose licence is copyleft."""
    found: list = []
    for item in json.loads(Path(path).read_text(encoding="utf-8")):
        if COPYLEFT.search(str(item.get("license", ""))):
            found.append(Finding(item["name"].lower(), str(item.get("version", "")), f"{path.name}:{item['name']}",
                                 "npm", item["license"]))
    return found


def scan_listing(path: Path) -> list:
    """An npm lockfile's or a vendored list's findings, by the file's name."""
    return scan_lockfile(path) if Path(path).name.endswith("package-lock.json") else scan_vendored(path)


def check_listings(spec: Spec, project_dir: Path) -> list:
    """Problems with the lockfiles and vendored lists the spec names, checked by group.

    A group found only from such files (``"detectFrom": "lockfile"``, the web UI) is
    complete: what it lists must also be in one of its files.
    """
    problems: list = []
    by_group: dict = {}
    for relative, group in sorted(spec.lockfiles.items()):
        path = Path(project_dir) / relative
        if not path.is_file():
            problems.append(f"{relative}, which the spec names, is missing")
            continue
        by_group.setdefault(group, {})[relative] = scan_listing(path)
    for group, findings in sorted(by_group.items()):
        complete = spec.groups[group].get("detectFrom") == "lockfile"
        problems += check_group(spec, group, findings, complete)
    return problems


def check_group(spec: Spec, group: str, findings: dict, complete: bool) -> list:
    """Problems with the findings ``{artifact: [Finding]}`` of ``group``; [] if none.

    One problem per component and version, naming the artifacts and one path.
    ``complete``: every artifact of the group was read, so a package the spec lists
    for the group and no artifact holds is a problem too.
    """
    missing: dict = {}
    seen: set = set()
    problems: list = []
    for artifact, items in sorted(findings.items()):
        problems += _licence_file_problems(spec, group, artifact, items)
        for finding in items:
            if finding.kind == LICENCE_FILE:
                continue
            seen.add((finding.name, finding.version))
            package = spec.package(finding.name, finding.version)
            if package is not None and group in package.groups:
                continue
            if spec.skipped(finding.kind, finding.name):
                continue
            entry = missing.setdefault((finding.name, finding.version), [finding, set()])
            entry[1].add(artifact)
    for (name, version), (finding, artifacts) in sorted(missing.items()):
        listed = sorted(p.version for p in spec.packages if p.name == name and group in p.groups)
        hint = (
            f"the spec lists {name} for {group} at {', '.join(listed)} only"
            if listed
            else f"the spec does not list {name} for {group}"
        )
        shown = sorted(artifacts)
        problems.append(
            f"{shown[0]}{f' and {len(shown) - 1} more' if len(shown) > 1 else ''} hold "
            f"{name} {version} ({finding.kind}, {finding.path}"
            f"{', ' + finding.licence if finding.licence else ''}), and {hint}: add its source to "
            "third-party-sources.json (python -m lma_sdk._core.sources pin --help)"
        )
    if complete:
        for package in spec.for_group(group):
            if package.key not in seen:
                problems.append(
                    f"third-party-sources.json lists {package.name} {package.version} for {group}, "
                    f"which none of its {len(findings)} artifact(s) holds: update or remove it"
                )
    return problems


def _licence_file_problems(spec: Spec, group: str, artifact: str, items: list) -> list:
    """The ``licenceFiles`` of each package of ``group`` that ``artifact`` holds and that
    it does not carry with the pinned SHA-256."""
    carried: dict = {}
    for finding in items:
        if finding.kind == LICENCE_FILE:
            carried.setdefault(finding.path, set()).add(finding.sha256)
    problems: list = []
    held = {(f.name, f.version) for f in items if f.kind != LICENCE_FILE}
    for package in spec.for_group(group):
        if package.key not in held:
            continue
        for item in package.licence_files:
            found = carried.get(item.path)
            if not found:
                problems.append(f"{artifact} holds {package.name} {package.version} but not its licence file /{item.path}")
            elif item.sha256 not in found:
                problems.append(
                    f"{artifact} holds {package.name} {package.version}, and its /{item.path} does not have "
                    f"the SHA-256 third-party-sources.json pins ({item.origin})"
                )
    return problems
