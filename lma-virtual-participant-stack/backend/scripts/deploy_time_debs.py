# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Debian packages the Virtual Participant image is published without.

Debian builds ffmpeg with GPL-licensed codec libraries (libx264, libx265 and
others). For the EC2 and FARGATE launch types (``LMA_DEPLOY_TIME_COMPONENTS=omit``)
the image is published without ffmpeg's binary packages and every package that is
installed only because of them; the stack's ImageBootstrap downloads the same
packages, at the versions pinned in ``deploy-time-debian-packages.json``, from
snapshot.debian.org in the deploying account and unpacks them under
``/opt/lma-ffmpeg`` (``/usr/local/bin/ffmpeg`` runs the binary from there).

The set is computed from the dpkg database of the image as built, with ffmpeg
installed: every installed package that is not reachable through ``Depends`` and
``Pre-Depends`` from a manually installed package without passing through a binary
package of the ``ffmpeg`` source package. (``pulseaudio`` needs
``libasound2-plugins``, whose a52 and rate plugins link libavcodec. The image
installs a stand-in package that provides ``libasound2-plugins`` instead, see
``install-os-packages.sh``: the VP's audio goes through PulseAudio, not ALSA.)

Commands, run inside the image build (standard library only):

``report``
    print the set, as JSON, for ``scripts/pin_deploy_time_debs.py``.
``purge LOCK``
    check the set against the lock for this architecture, check that every
    relation of every pinned package is satisfied by the packages that stay plus
    the pinned ones, and that every relation of every package that stays is
    satisfied by the packages that stay, then ``dpkg --purge`` the set (without
    forcing anything, so dpkg's database stays consistent). Any mismatch stops the build,
    and so does a pinned package of which Debian's security archive has a newer
    version (the image would otherwise get the older one at deployment), unless
    ``LMA_STALE_DEBIAN_PINS=warn`` (a build argument, for rebuilding a release
    whose pins Debian has since updated); a newer version from elsewhere is a
    warning.
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

STATUS = Path("/var/lib/dpkg/status")
EXTENDED_STATES = Path("/var/lib/apt/extended_states")
#: The source package whose binaries are left out, with everything only they need.
ROOT_SOURCES = frozenset({"ffmpeg"})
#: Files that must not be in the image once the set is purged.
FORBIDDEN_GLOBS = (
    "usr/bin/ffmpeg",
    "usr/bin/ffprobe",
    "usr/lib/*/libavcodec.so*",
    "usr/lib/*/libavformat.so*",
    "usr/lib/*/libavfilter.so*",
    "usr/lib/*/libavdevice.so*",
    "usr/lib/*/libpostproc.so*",
    "usr/lib/*/libx264.so*",
    "usr/lib/*/libx265.so*",
    "usr/lib/*/libxvidcore.so*",
    "usr/lib/*/librubberband.so*",
    "usr/lib/*/libvidstab.so*",
)


# --- the dpkg database -----------------------------------------------------------


@dataclass
class Package:
    name: str
    version: str
    architecture: str
    source: str
    source_version: str
    depends: str = ""
    pre_depends: str = ""
    provides: str = ""
    installed_size: int = 0
    installed: bool = True
    fields: dict = field(default_factory=dict)


def parse_stanzas(text: str) -> list[dict[str, str]]:
    """The stanzas of a deb822 file (dpkg's status, a package's control)."""
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last = ""
    for line in text.splitlines():
        if not line.strip():
            if current:
                stanzas.append(current)
            current, last = {}, ""
            continue
        if line[0] in " \t" and last:
            current[last] += "\n" + line
            continue
        key, _, value = line.partition(":")
        last = key.strip()
        current[last] = value.strip()
    if current:
        stanzas.append(current)
    return stanzas


def _source(stanza: dict[str, str]) -> tuple[str, str]:
    """``(source package, source version)``: ``Source: name (version)`` or the binary's own."""
    raw = stanza.get("Source", "").strip()
    if not raw:
        return stanza["Package"], stanza.get("Version", "")
    match = re.match(r"^(\S+)(?:\s+\((\S+)\))?$", raw)
    if not match:
        return raw, stanza.get("Version", "")
    return match.group(1), match.group(2) or stanza.get("Version", "")


def parse_status(text: str) -> dict[str, Package]:
    """Installed packages by name (this image has one architecture per name)."""
    packages: dict[str, Package] = {}
    for stanza in parse_stanzas(text):
        if "Package" not in stanza:
            continue
        status = stanza.get("Status", "install ok installed").split()
        if status[-1] != "installed":
            continue
        source, source_version = _source(stanza)
        try:
            size = int(stanza.get("Installed-Size", "0") or 0)
        except ValueError:
            size = 0
        packages[stanza["Package"]] = Package(
            name=stanza["Package"],
            version=stanza.get("Version", ""),
            architecture=stanza.get("Architecture", ""),
            source=source,
            source_version=source_version,
            depends=stanza.get("Depends", ""),
            pre_depends=stanza.get("Pre-Depends", ""),
            provides=stanza.get("Provides", ""),
            installed_size=size,
            fields=stanza,
        )
    return packages


def auto_installed(text: str) -> set[str]:
    """Names apt marked automatically installed (``/var/lib/apt/extended_states``)."""
    return {
        s["Package"]
        for s in parse_stanzas(text)
        if "Package" in s and s.get("Auto-Installed", "0").strip() == "1"
    }


# --- relations and versions ------------------------------------------------------

_RELATION = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9+.-]*)(?::(?P<arch>[a-z0-9-]+))?"
    r"(?:\s*\((?P<op><<|<=|=|>=|>>|<|>)\s*(?P<version>[^)\s]+)\s*\))?"
    r"(?:\s*\[[^]]*\])?(?:\s*<[^>]*>)*$"
)


def parse_relations(text: str) -> list[list[tuple[str, str, str]]]:
    """``Depends``-style text as clauses of alternatives ``(name, op, version)``."""
    clauses = []
    for clause in (text or "").replace("\n", " ").split(","):
        clause = clause.strip()
        if not clause:
            continue
        alternatives = []
        for alternative in clause.split("|"):
            match = _RELATION.match(alternative.strip())
            if not match:
                raise ValueError(f"cannot read the relation {alternative.strip()!r}")
            alternatives.append((match["name"], match["op"] or "", match["version"] or ""))
        clauses.append(alternatives)
    return clauses


def _order(char: str) -> int:
    if char == "~":
        return -1
    if char.isdigit():
        return 0
    if char.isalpha():
        return ord(char)
    return ord(char) + 256


def _compare_part(a: str, b: str) -> int:
    """dpkg's comparison of an upstream version or a Debian revision."""
    while a or b:
        first_diff = 0
        while (a and not a[0].isdigit()) or (b and not b[0].isdigit()):
            ac = _order(a[0]) if a else 0
            bc = _order(b[0]) if b else 0
            if ac != bc:
                return ac - bc
            a, b = a[1:], b[1:]
        da = re.match(r"^\d*", a).group(0)
        db = re.match(r"^\d*", b).group(0)
        a, b = a[len(da) :], b[len(db) :]
        first_diff = int(da or 0) - int(db or 0)
        if first_diff:
            return first_diff
    return 0


def _split_version(version: str) -> tuple[int, str, str]:
    epoch, _, rest = version.rpartition(":") if ":" in version else ("0", "", version)
    upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "")
    return int(epoch or 0), upstream, revision


def compare_versions(a: str, b: str) -> int:
    """Negative, zero or positive as Debian version ``a`` is lower, equal or higher."""
    ea, ua, ra = _split_version(a)
    eb, ub, rb = _split_version(b)
    if ea != eb:
        return ea - eb
    return _compare_part(ua, ub) or _compare_part(ra, rb)


def satisfies(version: str, op: str, wanted: str) -> bool:
    if not op:
        return True
    result = compare_versions(version, wanted)
    return {
        "<<": result < 0,
        "<": result <= 0,
        "<=": result <= 0,
        "=": result == 0,
        ">=": result >= 0,
        ">": result >= 0,
        ">>": result > 0,
    }[op]


class Available:
    """Packages and what they provide, to check relations against."""

    def __init__(self, versions: dict[str, str], provides: dict[str, str]):
        self.versions: dict[str, str] = dict(versions)
        self.virtual: dict[str, list[str]] = {}
        for package, text in provides.items():
            for clause in parse_relations(text):
                for name, _, version in clause:
                    self.virtual.setdefault(name, []).append(version or "")

    def satisfied(self, clause: list[tuple[str, str, str]]) -> bool:
        for name, op, version in clause:
            if name in self.versions and satisfies(self.versions[name], op, version):
                return True
            for provided in self.virtual.get(name, []):
                if not op or (provided and satisfies(provided, op, version)):
                    return True
        return False


# --- the set ---------------------------------------------------------------------


def _targets(packages: dict[str, Package], provided_by: dict[str, list[str]], pkg: Package):
    for clause in parse_relations(pkg.pre_depends) + parse_relations(pkg.depends):
        for name, _, _ in clause:
            if name in packages:
                yield name
            for provider in provided_by.get(name, []):
                yield provider


def _is_root(pkg: Package, auto: set[str]) -> bool:
    """Installed on purpose, or kept by apt regardless (Essential, required, protected)."""
    f = pkg.fields
    return (
        pkg.name not in auto
        or f.get("Essential") == "yes"
        or f.get("Protected") == "yes"
        or f.get("Priority") in ("required", "important")
    )


def _closure(packages: dict[str, Package], provided_by: dict, start, stop: set[str]) -> set[str]:
    seen: set[str] = set()
    stack = list(start)
    while stack:
        name = stack.pop()
        if name in seen or name in stop:
            continue
        seen.add(name)
        stack.extend(_targets(packages, provided_by, packages[name]))
    return seen


def deploy_time_set(packages: dict[str, Package], auto: set[str]) -> set[str]:
    """The installed packages only the ffmpeg source package's binaries need.

    Those binaries and everything they depend on, less what the image needs
    without them: what is reachable from a root without passing through one of
    them. A package nothing depends on that is not a root (an orphan apt would
    autoremove) is not ffmpeg's, and stays.
    """
    excluded = {name for name, pkg in packages.items() if pkg.source in ROOT_SOURCES}
    provided_by: dict[str, list[str]] = {}
    for name, pkg in packages.items():
        for clause in parse_relations(pkg.provides):
            for virtual, _, _ in clause:
                provided_by.setdefault(virtual, []).append(name)
    roots = [n for n, p in packages.items() if _is_root(p, auto) and n not in excluded]
    kept = _closure(packages, provided_by, roots, excluded)
    return _closure(packages, provided_by, excluded, set()) - kept


def report(packages: dict[str, Package], names: set[str]) -> list[dict]:
    rows = []
    for name in sorted(names):
        pkg = packages[name]
        rows.append(
            {
                "package": name,
                "version": pkg.version,
                "architecture": pkg.architecture,
                "source": pkg.source,
                "sourceVersion": pkg.source_version,
                "depends": ", ".join(t for t in (pkg.pre_depends, pkg.depends) if t),
                "installedSize": pkg.installed_size,
            }
        )
    return rows


def dpkg_architecture() -> str:
    return subprocess.run(
        ["dpkg", "--print-architecture"], check=True, capture_output=True, text=True
    ).stdout.strip()


def security_origin(package: str, version: str) -> bool:
    """Whether apt has ``version`` of ``package`` from a Debian security suite."""
    out = subprocess.run(
        ["apt-cache", "madison", package], check=False, capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) == 3 and parts[1] == version and "-security" in parts[2]:
            return True
    return False


def unmet_after_purge(packages: dict[str, Package], names: set[str]) -> list[str]:
    """Relations of the packages that stay that only the purged set satisfies.

    ``dpkg --purge`` refuses to remove a package another installed package depends
    on, so each of these would stop the purge.
    """
    staying = {n: p for n, p in packages.items() if n not in names}
    available = Available(
        {n: p.version for n, p in staying.items()},
        {n: p.provides for n, p in staying.items() if p.provides},
    )
    unmet = []
    for name, pkg in sorted(staying.items()):
        for clause in parse_relations(pkg.pre_depends) + parse_relations(pkg.depends):
            if not available.satisfied(clause):
                shown = " | ".join(f"{n} ({o} {v})" if o else n for n, o, v in clause)
                unmet.append(f"{name} stays and needs {shown}, which only the purged packages provide")
    return unmet


def check_against_lock(
    packages: dict[str, Package],
    names: set[str],
    lock: dict,
    arch: str,
    from_security=security_origin,
    stale_security: str = "stop",
) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` of the set computed here against the lock's pins."""
    errors: list[str] = []
    warnings: list[str] = []
    pinned = {p["package"]: p for p in (lock.get("architectures") or {}).get(arch) or []}
    if not pinned:
        return [f"the lock pins no packages for {arch}"], warnings
    missing, extra = sorted(names - set(pinned)), sorted(set(pinned) - names)
    if missing:
        errors.append(
            "installed only for ffmpeg here, and not pinned: " + ", ".join(missing)
        )
    if extra:
        errors.append("pinned, and not installed only for ffmpeg here: " + ", ".join(extra))
    for name in sorted(names & set(pinned)):
        installed, pin = packages[name].version, pinned[name]["version"]
        if installed == pin:
            continue
        text = f"{name}: the archive installed {installed}, the lock pins {pin}"
        if compare_versions(installed, pin) > 0 and from_security(name, installed):
            text += ", and the newer version is a Debian security update"
            if stale_security == "warn":
                warnings.append(text + " (LMA_STALE_DEBIAN_PINS=warn)")
            else:
                errors.append(text + "; LMA_STALE_DEBIAN_PINS=warn builds with the pins anyway")
        else:
            warnings.append(text)
    staying = {n: p for n, p in packages.items() if n not in names}
    available = Available(
        {**{n: p.version for n, p in staying.items()},
         **{n: p["version"] for n, p in pinned.items()}},
        {n: p.provides for n, p in staying.items() if p.provides},
    )
    errors.extend(unmet_after_purge(packages, names))
    for name, pin in sorted(pinned.items()):
        for clause in parse_relations(pin.get("depends", "")):
            if not available.satisfied(clause):
                shown = " | ".join(f"{n} ({o} {v})" if o else n for n, o, v in clause)
                errors.append(f"{name} {pin['version']} needs {shown}, which nothing here provides")
    return errors, warnings


def _fail(lines: list[str]) -> None:
    for line in lines:
        print(f"deploy_time_debs: {line}", file=sys.stderr)
    print(
        "deploy_time_debs: regenerate the pins with "
        "lma-virtual-participant-stack/scripts/pin_deploy_time_debs.py",
        file=sys.stderr,
    )
    sys.exit(1)


def main(argv: list[str]) -> None:
    if not argv or argv[0] not in ("report", "purge"):
        print("usage: deploy_time_debs.py report | purge LOCK", file=sys.stderr)
        sys.exit(2)
    packages = parse_status(STATUS.read_text())
    auto = auto_installed(EXTENDED_STATES.read_text()) if EXTENDED_STATES.exists() else set()
    names = deploy_time_set(packages, auto)
    if argv[0] == "report":
        print(json.dumps({"architecture": dpkg_architecture(), "packages": report(packages, names)}, indent=1))
        return
    lock = json.loads(Path(argv[1]).read_text())
    arch = dpkg_architecture()
    stale = os.environ.get("LMA_STALE_DEBIAN_PINS", "stop") or "stop"
    if stale not in ("stop", "warn"):
        _fail([f"LMA_STALE_DEBIAN_PINS must be stop or warn, not {stale!r}"])
    errors, warnings = check_against_lock(packages, names, lock, arch, stale_security=stale)
    for line in warnings:
        print(f"deploy_time_debs: warning: {line}", file=sys.stderr)
    if errors:
        _fail(errors)
    size = sum(packages[n].installed_size for n in names)
    print(f"deploy_time_debs: purging {len(names)} packages ({size} KiB installed) added at deployment")
    subprocess.run(
        ["dpkg", "--purge", *sorted(names)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    left = sorted(set(parse_status(STATUS.read_text())) & names)
    if left:
        _fail([f"still installed after the purge: {', '.join(left)}"])
    found = [p for pattern in FORBIDDEN_GLOBS for p in glob.glob("/" + pattern)]
    if found:
        _fail([f"still in the image after the purge: {', '.join(sorted(found))}"])


if __name__ == "__main__":
    main(sys.argv[1:])
