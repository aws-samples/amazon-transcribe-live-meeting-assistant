# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every documentation page has an entry in the docs site's sidebar (no AWS).

`docs-site/setup.sh` publishes every `docs/*.md` page except `README.md` and
`INDEX.md` (the site has its own landing page), but a page reaches the sidebar
only through a `slug:` entry in `docs-site/astro.config.mjs`. A page without one
is built and can be reached from a link, but is absent from the navigation.
`make docs-build` runs `docs-site/sync-sidebar.mjs`, which files such a page
under "New & Uncategorized" at build time. These tests hold the committed
sidebar to the same completeness: every published page has an entry, either in
a curated section or in that generated section (the slugs between the
AUTO-SIDEBAR markers count). They do not check which section a page is in.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs"
ASTRO_CONFIG = REPO_ROOT / "docs-site" / "astro.config.mjs"

#: Pages setup.sh does not publish as pages of their own.
NOT_PUBLISHED = frozenset({"README.md", "INDEX.md"})

#: Published pages deliberately left out of the sidebar, each with its reason.
#: Empty: every published page is in the navigation.
NOT_IN_NAVIGATION: dict[str, str] = {}

SLUG = re.compile(r'slug:\s*"([^"]+)"')
#: A doc that is a stub for a standalone HTML page (docs/<name>.md beside
#: docs/<name>.html) is placed by a sidebar link straight to that page; the
#: same rule as docs-site/sync-sidebar.mjs.
HTML_LINK = re.compile(r'link:\s*"[^"]*/([^"/]+)\.html"')


def _published_slugs() -> set[str]:
    return {
        path.stem.lower()
        for path in DOCS_DIR.glob("*.md")
        if path.name not in NOT_PUBLISHED and path.name not in NOT_IN_NAVIGATION
    }


def _sidebar_slugs() -> list[str]:
    config = ASTRO_CONFIG.read_text(encoding="utf-8")
    return SLUG.findall(config) + HTML_LINK.findall(config)


def test_every_published_page_is_in_the_sidebar():
    missing = sorted(_published_slugs() - set(_sidebar_slugs()))
    assert not missing, (
        f"docs pages with no sidebar entry in {ASTRO_CONFIG.relative_to(REPO_ROOT)}: {missing}. "
        "Add each to its section (next to the pages docs/INDEX.md lists it with), "
        "or to NOT_IN_NAVIGATION here with the reason."
    )


def test_every_sidebar_entry_is_a_page():
    pages = {path.stem.lower() for path in DOCS_DIR.glob("*.md") if path.name not in NOT_PUBLISHED}
    # "index" is the site's own landing page (docs-site/src/content/docs/index.mdx).
    unknown = sorted(set(_sidebar_slugs()) - pages - {"index"})
    assert not unknown, f"sidebar entries with no docs page: {unknown}"


def test_no_page_is_in_the_sidebar_twice():
    slugs = _sidebar_slugs()
    repeated = sorted({slug for slug in slugs if slugs.count(slug) > 1})
    assert not repeated, f"pages listed more than once in the sidebar: {repeated}"


def test_the_exceptions_name_pages_that_exist():
    absent = sorted(name for name in NOT_IN_NAVIGATION if not (DOCS_DIR / name).is_file())
    assert not absent, f"NOT_IN_NAVIGATION names pages that do not exist: {absent}"
