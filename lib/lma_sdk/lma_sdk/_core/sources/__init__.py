# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The source code a publish ships with its release, for third-party components
that no distribution package manager installed.

The components, their exact versions, where each one's source comes from and its
SHA-256 are listed in the checked-in spec ``third-party-sources.json`` at the
repository root (:mod:`.spec`). A publish

* reads every image it builds, and the web UI's lockfile, for the components the
  spec's detectors name, and for any other npm or PyPI package whose licence is
  MPL, EPL, GPL or LGPL, and fails unless the spec lists each one at the version
  found, for that image (:mod:`.detect`);
* downloads each listed source, checks it against the pinned SHA-256, assembles the
  ones that are built from several files (the transcriber's static ffmpeg), and
  uploads them to ``<prefix>/<version>/sources/<package>-<version>.<ext>`` with
  ``sources/SOURCES-MANIFEST.json`` (:mod:`.collect`).

Each image's ``SOURCES.txt`` notice is rendered from the spec (:func:`.spec.render_notice`);
``python -m lma_sdk._core.sources notices`` rewrites the checked-in copies, and
``python -m lma_sdk._core.sources pin`` records a new version.
"""

from .spec import SPEC_FILE, SourcesError, load_spec  # noqa: F401
