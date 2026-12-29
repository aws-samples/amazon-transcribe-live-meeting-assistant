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
    for name in ("THIRD-PARTY-LICENSES.txt", "NOTICE", "LICENSE", "DEPLOY-TIME-COMPONENTS.txt"):
        assert f"/srv/notices/{name}" in dockerfile
    assert "dpkg-query -W -f='${source:Package} ${source:Version}" in dockerfile
    assert "https://snapshot.debian.org/package/" in dockerfile
    offer = (CONTEXTS["virtual participant"] / "notices" / "SOURCE-OFFER.txt.in").read_text()
    assert "ffmpeg" in offer and "/usr/share/common-licenses/" in offer


def test_the_transcriber_image_carries_ffmpegs_licence_and_source() -> None:
    dockerfile = (CONTEXTS["transcriber"] / "Dockerfile").read_text()
    assert "cp COPYING.LGPLv2.1 /usr/local/share/doc/ffmpeg/" in dockerfile
    assert "https://snapshot.debian.org/package/ffmpeg/${version}/" in dockerfile
    assert "COPY --from=ffmpeg-build /usr/local/share/doc/ffmpeg/ /usr/share/doc/lma/ffmpeg/" in dockerfile
    assert "COPY notices/ /usr/share/doc/lma/" in dockerfile
    # No GPL or nonfree part is enabled, which is what makes the LGPL text the right one.
    assert "--enable-gpl" not in dockerfile and "--enable-nonfree" not in dockerfile
