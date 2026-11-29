# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting page's Live panel, in the web UI, as the meeting's owner.

Creates a synthetic meeting in progress owned by the Cognito test user (a START
with live guidance and the whiteboards' assistant on, and a short
conversation on the CallDataStream), applies the Retrospective playbook to it
as the test user (applyMeetingPlaybook), publishes a guidance item and a
`meeting` notification to it with the stack's own publisher before the page is
opened, and opens its page in headless Chromium signed in as the test user.
Then, at 1500 pixels wide:

1. the Live panel is open, titled Live panel, and its status line names the
   playbook, the whiteboards being updated and live guidance being on;
2. the guidance card is in the panel's feed, and the `meeting` notification is
   not; the Notifications drawer is offered and, opened, holds the `meeting`
   notification and not the guidance;
3. a guidance item published while the page is open appears at the top of the
   feed, marked New, without the drawer opening by itself;
4. the playbook's quick actions are buttons above the chat;
5. Ask the assistant on a card attaches it to the chat's next question;
6. Dismiss removes a card;
7. the Whiteboards tab is marked Live;
8. in dark mode (Cloudscape's class on the page's body) the chat frame is dark;
9. at 1000 pixels, the panel opened over the tabs starts below the row of tabs.

No model is called by the page (the playbook's whiteboards may get one run of
the whiteboards' assistant, billed to the meeting). Every call names the one
meeting, which is removed by its CallId at the end. See
docs/web-ui-guide.md#the-live-panel.
"""

from __future__ import annotations

import re
import time
import urllib.parse
from typing import Any

import cognito_test_user
from mcp_api_key_probe import ProbeError
from mcp_meeting_tools_probe import _claims
from meeting_notifications_probe import _publisher
from meeting_whiteboards_probe import CONVERSATION, Deployment, Meeting, Probe
from ws_stream_probe import _mint_tokens

BEFORE_TITLE = "Ask who owns the release notes"
LIVE_TITLE = "Possibly inaccurate: the support window"
#: What the sources say, which heads a fact check's card (guidance-feed.js factCheckHeadline).
LIVE_HEADLINE = "The support window is 12 months, not 6."
MEETING_TITLE = "Asked to be added to the participant list"
PAGE_WAIT_MS = 60000
APPLY = (
    "mutation A($i: ApplyMeetingPlaybookInput!) { applyMeetingPlaybook(input: $i) {"
    " CallId Playbook { SkillId DisplayName QuickActions { Label } } } }"
)


def _sign_in(page, app_url: str, username: str, password: str, call_id: str) -> None:
    page.goto(f"{app_url.rstrip('/')}/#/calls/{urllib.parse.quote(call_id, safe='')}")
    page.get_by_label(re.compile("^(Username|Email)$")).first.fill(username)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in").click()
    page.get_by_text(call_id).first.wait_for(timeout=PAGE_WAIT_MS)


def _open_panel(page) -> None:
    button = page.get_by_role("button", name=re.compile("^Live panel"))
    button.wait_for(timeout=PAGE_WAIT_MS)
    if button.get_attribute("aria-pressed") != "true":
        button.click()
    page.get_by_test_id("live-panel").wait_for(state="visible", timeout=PAGE_WAIT_MS)


def _titles(page) -> list[str]:
    cards = page.get_by_test_id("live-guidance-card")
    return [card.get_by_role("heading").inner_text() for card in cards.all()]


def _wide(pw, app_url, username, password, call_id, publish_live) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    browser = pw.chromium.launch(headless=True)
    try:
        page = browser.new_context(viewport={"width": 1500, "height": 1000}).new_page()
        _sign_in(page, app_url, username, password, call_id)
        _open_panel(page)
        panel = page.get_by_test_id("live-panel")
        page.get_by_test_id("live-guidance-card").first.wait_for(timeout=PAGE_WAIT_MS)
        seen["title"] = panel.locator(".live-panel-title").inner_text()
        seen["status"] = page.get_by_test_id("live-status").inner_text()
        seen["cards_before"] = _titles(page)
        seen["panel_text_has_meeting_notice"] = MEETING_TITLE in panel.inner_text()
        quick = page.get_by_test_id("live-quick-actions")
        seen["quick_actions"] = [b.inner_text() for b in quick.get_by_role("button").all()] if quick.count() else []
        seen["whiteboards_tab_live"] = page.get_by_test_id("whiteboards-tab-live").count() > 0

        # Time for the page's subscription to be acknowledged, then a live arrival.
        page.wait_for_timeout(5000)
        publish_live()
        live_card = page.locator("[data-testid='live-guidance-card']", has_text=LIVE_HEADLINE).first
        live_card.wait_for(timeout=PAGE_WAIT_MS)
        seen["cards_after"] = _titles(page)
        seen["live_card_new"] = "live-card-new" in (live_card.get_attribute("class") or "")
        seen["drawer_opened_by_itself"] = page.locator("[data-testid='meeting-notifications']").is_visible()

        # The drawer holds the meeting notice and not the guidance.
        page.get_by_role("button", name=re.compile("^Notifications")).first.click()
        drawer = page.locator("[data-testid='meeting-notifications']").first
        drawer.wait_for(state="visible", timeout=PAGE_WAIT_MS)
        drawer_text = drawer.inner_text()
        seen["drawer_has_meeting_notice"] = MEETING_TITLE in drawer_text
        seen["drawer_has_guidance"] = BEFORE_TITLE in drawer_text or LIVE_HEADLINE in drawer_text
        page.get_by_role("button", name="Close notifications").first.click()
        page.wait_for_timeout(1000)
        _open_panel(page)

        # Ask the assistant about a card.
        card = page.locator("[data-testid='live-guidance-card']", has_text=BEFORE_TITLE).first
        card.get_by_role("button", name="Ask the assistant").click()
        frame = page.frame_locator("iframe.meeting-assistant-chat")
        label = frame.locator("#askContextLabel")
        label.wait_for(state="visible", timeout=PAGE_WAIT_MS)
        seen["ask_context_label"] = label.inner_text()
        frame.locator("#askContextRemove").click()

        # Dark mode reaches the chat frame.
        page.evaluate("document.body.classList.add('awsui-dark-mode')")
        page.wait_for_timeout(1500)
        seen["frame_dark"] = frame.locator("html.dark").count() == 1
        page.evaluate("document.body.classList.remove('awsui-dark-mode')")

        # Dismiss a card.
        card.get_by_role("button", name=f"Dismiss {BEFORE_TITLE}").click()
        page.wait_for_timeout(2000)
        seen["cards_after_dismiss"] = _titles(page)
    finally:
        browser.close()
    return seen


def _narrow(pw, app_url, username, password, call_id) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    browser = pw.chromium.launch(headless=True)
    try:
        page = browser.new_context(viewport={"width": 1000, "height": 900}).new_page()
        _sign_in(page, app_url, username, password, call_id)
        _open_panel(page)
        page.wait_for_timeout(1500)
        panel_box = page.get_by_test_id("live-panel").bounding_box()
        tabs_box = page.locator("[role='tablist']").first.bounding_box()
        seen["overlay"] = page.locator(".meeting-body-assistant-overlay").count() == 1
        seen["panel_top"] = panel_box["y"] if panel_box else None
        seen["tabs_bottom"] = tabs_box["y"] + tabs_box["height"] if tabs_box else None
        # Scrolled down at 800 pixels: the row of tabs sticks below the top
        # navigation, and the panel below the row.
        page.set_viewport_size({"width": 800, "height": 900})
        page.wait_for_timeout(1000)
        seen["height_before_scroll"] = page.evaluate("() => document.documentElement.scrollHeight")
        page.mouse.wheel(0, 1500)
        page.wait_for_timeout(1500)
        seen["height_after_scroll"] = page.evaluate("() => document.documentElement.scrollHeight")
        nav_box = page.locator("#top-navigation").bounding_box()
        tabs_box = page.locator("[role='tablist']").first.bounding_box()
        panel_box = page.get_by_test_id("live-panel").bounding_box()
        seen["scrolled"] = page.evaluate("() => window.scrollY") > 0
        seen["scrolled_nav_bottom"] = nav_box["y"] + nav_box["height"] if nav_box else None
        seen["scrolled_tabs_top"] = tabs_box["y"] if tabs_box else None
        seen["scrolled_tabs_bottom"] = tabs_box["y"] + tabs_box["height"] if tabs_box else None
        seen["scrolled_panel_top"] = panel_box["y"] if panel_box else None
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
        outputs.get("MCPServerUserPoolId")
        or outputs["CognitoUserPoolTokenIssuerUrl"].rsplit("/", 1)[-1]
    )
    tokens = _mint_tokens(
        deployment.session.region_name, pool_id, outputs["CognitoUserPoolClientId"], username, password
    )
    owner = _claims(tokens["id"]).get("cognito:username") or username
    probe = Probe(deployment, tokens["id"])
    meeting = Meeting(deployment, owner, assisted=True)
    observed: dict[str, Any] = {"call_id": meeting.call_id}
    app_url = outputs["ApplicationCloudfrontEndpoint"]
    try:
        meeting.start()
        if not meeting.wait_created():
            raise ProbeError(f"meeting {meeting.call_id} was not created")
        meeting.send(CONVERSATION[:6], 0)
        applied = probe.gql(APPLY, {"i": {"CallId": meeting.call_id, "SkillId": "retrospective"}})
        playbook = (applied.get("applyMeetingPlaybook") or {}).get("Playbook") or {}
        observed["playbook"] = playbook.get("DisplayName")
        observed["playbook_quick_actions"] = [a.get("Label") for a in playbook.get("QuickActions") or []]
        with _publisher(deployment) as notifications:

            def publish(**arguments: Any) -> None:
                notifications.publish_meeting_notification(meeting.call_id, source="integ-test", **arguments)

            publish(
                category="guidance",
                type="ask_question",
                title=BEFORE_TITLE,
                body="Nobody has said who writes them, or by when.",
                severity="suggestion",
                dedup_key="ask_question:topic:release-notes",
            )
            publish(
                category="meeting",
                type="participant_list_request",
                title=MEETING_TITLE,
                body="Someone opened the consent link and is not on the participant list.",
                severity="suggestion",
                dedup_key="participant_list_request:integ",
            )
            # The publish resolver writes before AppSync answers; the page reads them on load.
            time.sleep(2)
            with sync_playwright() as pw:
                observed["wide"] = _wide(
                    pw,
                    app_url,
                    username,
                    password,
                    meeting.call_id,
                    lambda: publish(
                        category="guidance",
                        type="fact_check",
                        title=LIVE_TITLE,
                        body=f"**What the sources say:** {LIVE_HEADLINE}",
                        severity="warning",
                        dedup_key="fact_check:claim:support-window",
                    ),
                )
                observed["narrow"] = _narrow(pw, app_url, username, password, meeting.call_id)
    finally:
        try:
            meeting.end()
        except Exception:  # noqa: BLE001 - cleanup below removes the rows either way
            pass
        meeting.cleanup()
    return observed
