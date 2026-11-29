# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A live meeting's page on a laptop's screen, in the web UI, as its owner.

Creates a synthetic meeting in progress owned by the Cognito test user (a START
with an agenda and a checklist, and a conversation of 24 lines on the
CallDataStream), and opens its page in headless Chromium signed in as the test
user at 1280x800, 1366x768 and 1440x900. At each size it reads:

1. whether the side navigation is open (it starts closed on a meeting's page);
2. the agenda and the checklist folded into one line above the transcript,
   with their progress and next item;
3. whether the newest transcript line is wholly in the window without the page
   being scrolled, and how many lines are;
4. the page's cumulative layout shift while it loads (the header keeps room
   for the consent setting and the cost, so their arrival moves nothing);
5. the speaker filter, one multiselect beside the search.

Then, at 1440x900: the agenda opens in full from the line and is still open
after a reload; and the side navigation, opened, is still open after a
reload. Both are put back as they were found.

No model is called. Every call names the one meeting, which is removed by its
CallId at the end. See docs/web-ui-guide.md#following-a-live-meeting-on-a-laptop.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

import cognito_test_user
from mcp_api_key_probe import ProbeError
from mcp_meeting_tools_probe import _claims
from meeting_whiteboards_probe import CONVERSATION, Deployment, Meeting
from ws_stream_probe import _mint_tokens

PAGE_WAIT_MS = 60000
SIZES = [(1280, 800), (1366, 768), (1440, 900)]
CHECKLIST = [
    {
        "ItemId": "c1",
        "Text": "Agree the launch date",
        "Kind": "topic",
        "Priority": "must",
        "Status": "covered",
    },
    {
        "ItemId": "c2",
        "Text": "Every tier has a price",
        "Kind": "topic",
        "Priority": "must",
        "Status": "open",
    },
    {
        "ItemId": "c3",
        "Text": "Name the support hours",
        "Kind": "topic",
        "Priority": "should",
        "Status": "open",
    },
]
#: Recorded before the page loads, so the shifts of the first paint are counted.
LAYOUT_SHIFT_SCRIPT = """
(() => { window.__lmaLayoutShift = 0;
  try { new PerformanceObserver((list) => { for (const entry of list.getEntries()) {
    if (!entry.hadRecentInput) window.__lmaLayoutShift += entry.value; } })
    .observe({ type: 'layout-shift', buffered: true }); } catch (e) { /* not measured */ } })();
"""
MEASURE = """
() => {
  const rows = [...document.querySelectorAll("[data-testid='transcript-scroll'] .transcript-row")];
  const box = document.querySelector("[data-testid='transcript-scroll']")?.getBoundingClientRect();
  const inWindow = (row) => {
    const r = row.getBoundingClientRect();
    return r.height > 0 && r.top >= Math.max(0, box ? box.top - 1 : 0)
      && r.bottom <= Math.min(window.innerHeight, box ? box.bottom + 1 : window.innerHeight);
  };
  const strip = document.querySelector("[data-testid='live-preparation-strip']");
  const part = (id) => {
    const button = strip?.querySelector(`[data-part='${id}']`);
    if (!button) return null;
    return [...button.querySelectorAll('.live-prep-name, .live-prep-progress, .live-prep-next')]
      .map((span) => span.textContent.trim()).join(' ');
  };
  const nav = [...document.querySelectorAll('nav')].some((n) => {
    const r = n.getBoundingClientRect();
    return r.width > 150 && r.x < 50 && r.height > 200;
  });
  return {
    rows: rows.length,
    rows_in_window: rows.filter(inWindow).length,
    newest_in_window: rows.length > 0 && inWindow(rows[rows.length - 1]),
    scrolled: window.scrollY,
    nav_open: nav,
    agenda_part: part('agenda'),
    checklist_part: part('checklist'),
    speaker_select: Boolean(document.querySelector("[data-testid='transcript-toolbar'] [aria-label='Speakers to show']")),
    layout_shift: Math.round((window.__lmaLayoutShift || 0) * 10000) / 10000,
  };
}
"""


def _meeting_url(app_url: str, call_id: str) -> str:
    return f"{app_url.rstrip('/')}/#/calls/{urllib.parse.quote(call_id, safe='')}"


def _sign_in(page, app_url: str, username: str, password: str, call_id: str) -> None:
    page.goto(_meeting_url(app_url, call_id))
    page.get_by_label(re.compile("^(Username|Email)$")).first.fill(username)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in").click()
    page.get_by_text(call_id).first.wait_for(timeout=PAGE_WAIT_MS)


def _open(page, app_url: str, call_id: str, rows: int) -> None:
    page.goto(_meeting_url(app_url, call_id))
    # A goto that changes only the URL's fragment does not load the page again.
    page.reload()
    page.get_by_text(call_id).first.wait_for(timeout=PAGE_WAIT_MS)
    page.wait_for_function(
        "(n) => document.querySelectorAll(\"[data-testid='transcript-scroll'] .transcript-row\").length >= n",
        arg=rows,
        timeout=PAGE_WAIT_MS,
    )
    # The cost, the consent setting and the speakers arrive after the page.
    page.wait_for_timeout(5000)


def _sizes(pw, app_url, username, password, call_id, rows) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    browser = pw.chromium.launch(headless=True)
    try:
        first = browser.new_context(viewport={"width": 1440, "height": 900})
        _sign_in(first.new_page(), app_url, username, password, call_id)
        state = first.storage_state()
        first.close()
        for width, height in SIZES:
            context = browser.new_context(viewport={"width": width, "height": height}, storage_state=state)
            context.add_init_script(LAYOUT_SHIFT_SCRIPT)
            page = context.new_page()
            _open(page, app_url, call_id, rows)
            seen[f"{width}x{height}"] = page.evaluate(MEASURE)
            context.close()

        context = browser.new_context(viewport={"width": 1440, "height": 900}, storage_state=state)
        page = context.new_page()
        _open(page, app_url, call_id, rows)
        strip = page.get_by_test_id("live-preparation-strip")
        strip.locator("[data-part='agenda']").click()
        page.get_by_test_id("agenda-collapsible").wait_for(state="visible", timeout=PAGE_WAIT_MS)
        _open(page, app_url, call_id, rows)
        seen["agenda_open_after_reload"] = page.get_by_test_id("agenda-collapsible").count() == 1
        # Put it back: folded into the line.
        page.get_by_test_id("agenda-collapsible").locator("[aria-expanded='true']").first.click()
        page.wait_for_timeout(500)
        seen["agenda_folded_again"] = page.get_by_test_id("agenda-collapsible").count() == 0

        page.get_by_role("button", name="Open side navigation").first.click()
        page.wait_for_timeout(800)
        _open(page, app_url, call_id, rows)
        seen["nav_open_after_reload"] = page.evaluate(MEASURE)["nav_open"]
        page.get_by_role("button", name="Close side navigation").first.click()
        page.wait_for_timeout(800)
        seen["nav_closed_again"] = not page.evaluate(MEASURE)["nav_open"]
        context.close()
    finally:
        browser.close()
    return seen


def run_probe(stack_name: str, region: str | None = None) -> dict:
    """Run the scenario and report what it observed."""
    from playwright.sync_api import sync_playwright  # pylint: disable=import-outside-toplevel

    credentials = cognito_test_user.resolve(region)
    if credentials is None:
        raise cognito_test_user.CredentialsUnavailable(
            f"no Cognito test user configured — {cognito_test_user.describe_sources()}"
        )
    deployment = Deployment(stack_name, region)
    username, password = credentials
    outputs = deployment.outputs
    pool_id = (
        outputs.get("MCPServerUserPoolId") or outputs["CognitoUserPoolTokenIssuerUrl"].rsplit("/", 1)[-1]
    )
    tokens = _mint_tokens(
        deployment.session.region_name,
        pool_id,
        outputs["CognitoUserPoolClientId"],
        username,
        password,
    )
    owner = _claims(tokens["id"]).get("cognito:username") or username
    meeting = Meeting(deployment, owner, assisted=False)
    observed: dict[str, Any] = {"call_id": meeting.call_id}
    app_url = outputs["ApplicationCloudfrontEndpoint"]
    try:
        meeting.start(
            extra={
                "Checklist": CHECKLIST,
                "ChecklistUpdatedAt": "2026-01-01T00:00:00+00:00",
            }
        )
        if not meeting.wait_created():
            raise ProbeError(f"meeting {meeting.call_id} was not created")
        meeting.send(CONVERSATION, 0)
        with sync_playwright() as pw:
            observed.update(_sizes(pw, app_url, username, password, meeting.call_id, len(CONVERSATION)))
    finally:
        try:
            meeting.end()
        except Exception:  # noqa: BLE001 - cleanup below removes the rows either way
            pass
        meeting.cleanup()
    return observed
