# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The licence notices the published Virtual Participant and transcriber images carry.

Each image's build context holds a copy of the repository's THIRD-PARTY-LICENSES.txt,
NOTICE and LICENSE (a Docker build cannot read outside its context, and the VP's
context is also the MicroVM image's build artifact). Refresh the copies with
``cp THIRD-PARTY-LICENSES.txt NOTICE LICENSE <context>/notices/``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTEXTS = {
    "virtual participant": ROOT / "lma-virtual-participant-stack" / "backend",
    "transcriber": ROOT / "lma-websocket-transcriber-stack" / "source" / "app",
}


@pytest.mark.parametrize("context", CONTEXTS.values(), ids=CONTEXTS.keys())
@pytest.mark.parametrize("name", ["THIRD-PARTY-LICENSES.txt", "NOTICE", "LICENSE"])
def test_the_context_copy_is_the_repository_file(context: Path, name: str) -> None:
    assert (context / "notices" / name).read_bytes() == (ROOT / name).read_bytes(), (
        f"{context / 'notices' / name} differs from {name}; copy it again"
    )


def test_the_vp_image_carries_the_notices_and_the_debian_source_list() -> None:
    dockerfile = (CONTEXTS["virtual participant"] / "Dockerfile").read_text()
    assert "/usr/share/doc/lma/" in dockerfile
    for name in ("THIRD-PARTY-LICENSES.txt", "NOTICE", "LICENSE", "DEPLOY-TIME-COMPONENTS.txt", "SOURCES.txt"):
        assert f"/srv/notices/{name}" in dockerfile
    assert "dpkg-query -W -f='${source:Package} ${source:Version}" in dockerfile
    assert "https://snapshot.debian.org/package/%s/%s/" in dockerfile
    assert "/usr/share/doc/lma/DEBIAN-SOURCES.txt" in dockerfile
    sources = (CONTEXTS["virtual participant"] / "notices" / "DEBIAN-SOURCES.txt.in").read_text()
    assert "/usr/share/common-licenses/" in sources and "snapshot.debian.org" in sources
    components = (CONTEXTS["virtual participant"] / "notices" / "DEPLOY-TIME-COMPONENTS.txt").read_text()
    assert "/opt/lma-ffmpeg/" in components and "https://snapshot.debian.org/" in components


@pytest.mark.parametrize("context", CONTEXTS.values(), ids=CONTEXTS.keys())
def test_no_notice_makes_a_written_offer(context: Path) -> None:
    texts = [f.read_text() for f in (context / "notices").iterdir()] + [(context / "Dockerfile").read_text()]
    for text in texts:
        assert "three years" not in text and "written offer" not in text.lower()


def test_the_transcriber_image_carries_ffmpegs_licence_and_exact_source() -> None:
    dockerfile = (CONTEXTS["transcriber"] / "Dockerfile").read_text()
    assert "cp COPYING.LGPLv2.1 /usr/local/share/doc/ffmpeg/" in dockerfile
    # The upstream release tarball, Debian's patches and the .dsc, each with its SHA-256.
    assert "https://ffmpeg.org/releases/ffmpeg-${upstream}.tar.xz" in dockerfile
    for name in ("${orig}", "${signature}", "${patches}", "${dsc}"):
        assert f'SHA-256 $(sum "{name}")' in dockerfile
    # dpkg-source -x needs the upstream signature the .dsc lists, so it is named too.
    assert 'signature="${orig}.asc"' in dockerfile and "these four" in dockerfile
    assert "https://snapshot.debian.org/package/ffmpeg/${version}/" in dockerfile
    assert "COPY --from=ffmpeg-build /usr/local/share/doc/ffmpeg/ /usr/share/doc/lma/ffmpeg/" in dockerfile
    assert "COPY notices/ /usr/share/doc/lma/" in dockerfile
    # No GPL or nonfree part is enabled, which is what makes the LGPL text the right one.
    assert "--enable-gpl" not in dockerfile and "--enable-nonfree" not in dockerfile


def test_the_notice_names_the_licence_the_repository_has() -> None:
    notice = (ROOT / "NOTICE").read_text()
    assert (ROOT / "LICENSE").read_text().startswith("MIT No Attribution")
    assert "MIT No Attribution License (MIT-0)" in notice
    assert "MIT License" not in notice
