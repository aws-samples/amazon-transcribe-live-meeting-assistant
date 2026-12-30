# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The repository's licence statements agree with LICENSE, which is MIT-0.

Three places state the licence: the header comment of each LMA-authored source file,
the root ``NOTICE``, and the first line of ``THIRD-PARTY-LICENSES.txt``, which names
the project the list belongs to. Each test below holds one of them to MIT-0 and to
Live Meeting Assistant (LMA).

A source header is the first :data:`HEADER_LINES` lines of a tracked file with one of
:data:`SOURCE_SUFFIXES`. A header that states a licence, in any of the forms
:func:`header_licence_problems` recognises, must state MIT-0; this file's own header
is held to that too. Files that carry another party's licence are listed in
:data:`THIRD_PARTY_FILES`, each with the reason; an entry whose file is gone, or whose
header no longer names another licence, fails :func:`test_third_party_allowlist_is_current`,
so the list cannot grow stale.

The file list comes from ``git ls-files``, so untracked files, ``node_modules`` and
build output are never read.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

#: Header comments are at the top of a file; 20 lines covers a shebang, an encoding
#: line and a multi-line block comment.
HEADER_LINES = 20


def _load_changed_areas():
    spec = importlib.util.spec_from_file_location(
        "changed_areas_for_licence_check", REPO / "scripts" / "ci" / "changed_areas.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Registered first: its dataclasses look their module up in sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CHANGED_AREAS = _load_changed_areas()

#: One list, in ``scripts/ci/changed_areas.py``: CI on a pull request runs this file
#: for a change to a file with one of these suffixes because that list says so.
SOURCE_SUFFIXES = frozenset(CHANGED_AREAS.LICENCE_HEADER_SUFFIXES)

#: Tracked files whose header states another party's licence, with the reason.
THIRD_PARTY_FILES: dict[str, str] = {
    "lma-ai-stack/source/ui/public/js/marked.min.js": (
        "the minified marked library, vendored unchanged; its own MIT licence header "
        "is kept as its licence requires, and THIRD-PARTY-LICENSES.txt lists it"
    ),
    "lma-ai-stack/source/ui/public/js/purify.min.js": (
        "the minified DOMPurify library, vendored unchanged under its own "
        "Apache-2.0/MPL-2.0 licence header"
    ),
    "lma-ai-stack/source/ui/src/components/virtual-participant-layout/VNCViewer.jsx": (
        "LMA-authored and MIT-0, but its header also carries the notice MPL-2.0 "
        "section 3.2(a) requires for the noVNC library it imports"
    ),
}

#: Entries of THIRD_PARTY_FILES that are LMA-authored and must still state MIT-0 beside
#: the third-party notice they carry.
MIT0_WITH_THIRD_PARTY_NOTICE = frozenset(
    {"lma-ai-stack/source/ui/src/components/virtual-participant-layout/VNCViewer.jsx"}
)

_SPDX = re.compile(r"SPDX-License-Identifier:\s*([^\s*/]+)")
_LICENSED_UNDER = re.compile(r"licen[cs]ed under\s+(?:the\s+)?(.{0,40})", re.IGNORECASE)
_MIT0 = re.compile(r"^(?:MIT-0\b|MIT No Attribution\b)", re.IGNORECASE)
_NAMED_LICENCE = re.compile(
    r"\b(?:MIT License|MIT Licensed|Apache License|Apache-2\.0|"
    r"GNU (?:Lesser |Affero )?General Public License|[AL]?GPL-?[23]|"
    r"Mozilla Public License|MPL-2\.0|BSD License|Amazon Software License)\b",
    re.IGNORECASE,
)


def header_licence_problems(header: str) -> list[str]:
    """What in ``header`` claims a licence other than MIT-0 (empty when nothing does)."""
    problems = []
    for match in _SPDX.finditer(header):
        if match.group(1) != "MIT-0":
            problems.append(f"SPDX-License-Identifier: {match.group(1)}")
    for match in _LICENSED_UNDER.finditer(header):
        if not _MIT0.match(match.group(1)):
            problems.append(match.group(0).strip())
    for match in _NAMED_LICENCE.finditer(header):
        problems.append(match.group(0))
    return problems


def tracked_source_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, check=True, capture_output=True, text=True
    ).stdout
    return sorted(
        path
        for path in out.split("\0")
        if path and Path(path).suffix in SOURCE_SUFFIXES and (REPO / path).is_file()
    )


def read_header(path: str) -> str:
    with open(REPO / path, encoding="utf-8", errors="replace") as handle:
        return "".join(line for _, line in zip(range(HEADER_LINES), handle))


# --- the detector itself ----------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.\n"
        "# SPDX-License-Identifier: MIT-0\n",
        "/*\n * Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.\n"
        " * SPDX-License-Identifier: MIT-0\n */\n",
        "# Copyright (c) 2025 Amazon.com\n# This file is licensed under the MIT-0 License.\n",
        "// Licensed under the MIT No Attribution License (MIT-0).\n",
        '"""A module whose header names no licence at all."""\n',
    ],
)
def test_mit0_headers_are_accepted(header):
    assert header_licence_problems(header) == []


@pytest.mark.parametrize(
    "header",
    [
        "# Copyright (c) 2025 Amazon.com\n# This file is licensed under the MIT License.\n",
        "/*\n * This file is licensed under the MIT License.\n */\n",
        "// SPDX-License-Identifier: Apache-2.0\n",
        "# SPDX-License-Identifier: MIT\n",
        '# Licensed under the Apache License, Version 2.0 (the "License").\n',
        "# Licensed under the Amazon Software License.\n",
    ],
)
def test_other_licence_headers_are_rejected(header):
    assert header_licence_problems(header)


# --- the repository ----------------------------------------------------------------


def test_lma_source_headers_claim_mit0_only():
    files = tracked_source_files()
    assert len(files) > 500, "git ls-files found too few source files to be the repository"
    offenders = {}
    for path in files:
        if path in THIRD_PARTY_FILES:
            continue
        problems = header_licence_problems(read_header(path))
        if problems:
            offenders[path] = problems
    assert not offenders, (
        "These files' headers state a licence other than MIT-0. Use the standard header "
        "('Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.' and "
        "'SPDX-License-Identifier: MIT-0'), or, for another party's file, add it to "
        f"THIRD_PARTY_FILES with the reason: {offenders}"
    )


def test_third_party_allowlist_is_current():
    tracked = set(tracked_source_files())
    for path, reason in THIRD_PARTY_FILES.items():
        assert reason.strip(), f"{path} needs a reason"
        assert path in tracked, f"{path} is no longer tracked; remove it from THIRD_PARTY_FILES"
        assert header_licence_problems(read_header(path)), (
            f"{path}'s header no longer names another licence; remove it from THIRD_PARTY_FILES"
        )
    assert MIT0_WITH_THIRD_PARTY_NOTICE <= THIRD_PARTY_FILES.keys()
    for path in MIT0_WITH_THIRD_PARTY_NOTICE:
        assert re.search(r"\bMIT-0\b", read_header(path)), f"{path}'s header no longer states MIT-0"


def test_notice_names_mit0():
    notice = (REPO / "NOTICE").read_text(encoding="utf-8")
    assert "MIT-0" in notice
    assert "MIT No Attribution" in notice
    assert "Live Meeting Assistant (LMA)" in notice
    assert not re.search(r"\bthe MIT License\b", notice), "NOTICE names the MIT License, not MIT-0"


def test_license_file_is_mit0():
    assert (REPO / "LICENSE").read_text(encoding="utf-8").startswith("MIT No Attribution")


def test_third_party_licenses_first_line_names_lma():
    first = (REPO / "THIRD-PARTY-LICENSES.txt").read_text(encoding="utf-8").splitlines()[0]
    assert "Live Meeting Assistant (LMA)" in first, first


def test_ci_runs_this_check_for_every_scanned_suffix():
    assert SOURCE_SUFFIXES, "changed_areas.py lists no licence header suffixes"
    assert "licence_headers" in CHANGED_AREAS.STEPS["demo_recorder"].areas
    for suffix in SOURCE_SUFFIXES:
        assert "licence_headers" in CHANGED_AREAS.areas_for(f"some/dir/file{suffix}"), suffix
