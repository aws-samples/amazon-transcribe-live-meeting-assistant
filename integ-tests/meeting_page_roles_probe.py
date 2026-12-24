# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting page as its owner, a user it is shared with, and a Participant, in the web UI.

Creates three throwaway users (with a permanent password and no invitation
message): the meeting's owner and a second User, both of the User role, and a
Participant. A synthetic meeting in progress owned by the first is started on
the CallDataStream with a short transcript. Then, in headless Chromium:

1. as the owner, the Share dialog says what sharing gives, adds the User's
   address on Enter, shares with the Participant's address still typed in the
   field on Submit, and closes, the header saying what the share did;
2. as the User it is shared with, the header offers Download and **Copy link to
   this meeting**, but neither Share nor **Delete meeting**;
3. as the Participant, a link to the meeting's own page (``#/calls/<id>``)
   opens the Participant's page of it (``#/shared-meetings/<id>``) with its
   transcript;
4. as the owner, "Skip to main content" moves the focus into the page's main
   region; "/" puts the focus in the assistant's question box (on a stack with
   the meeting assistant); **Theme › Dark** in the user menu turns the page dark
   and is still applied after a reload, and **Theme › System** follows the
   browser's preference again;
5. a first visit that opens on a meeting's page shows no welcome message there,
   and the meeting list shows it next;
6. while the meeting is live its agenda is a part of the one line above the
   transcript; after its END its page opens on the **Summary** tab, for the
   owner and for the Participant, with the agenda there and none on the
   Transcript tab.

No model is called by the page. The meeting is removed by its CallId, and the
users deleted, at the end.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import meeting_cleanup
import role_access_probe as probe
from live_meeting import read_meeting, wait_for
import ui_browser

PAGE_WAIT_MS = 60000
MEETING_RECORD_TIMEOUT_S = 90.0
LINES = [
    ("Ana", "Welcome, today we settle the launch date."),
    ("Ben", "Engineering can be ready in the first week of March."),
    ("Ana", "Then we launch on March fourth."),
]
ACCOUNTS = (("owner", "User"), ("cohost", "User"), ("participant", "Participant"))
AGENDA = "Launch date\nPricing tiers\nSupport plan"
WELCOME = "Welcome to Live Meeting Assistant"


def _put(deployment, record: dict) -> None:
    deployment.session.client("kinesis").put_record(
        StreamName=deployment.outputs["CallDataStreamName"],
        Data=json.dumps(record).encode(),
        PartitionKey=record["CallId"],
    )


def _tokens() -> dict:
    return {"AccessToken": "", "IdToken": "", "RefreshToken": ""}


def _start(deployment, call_id: str, owner: str, created_at: str) -> None:
    _put(
        deployment,
        {
            "EventType": "START",
            "CallId": call_id,
            "CustomerPhoneNumber": "Integ Test Page Roles",
            "SystemPhoneNumber": "LMA Integ Test",
            # With no access token the processor makes AgentId the Owner.
            "AgentId": owner,
            "CreatedAt": created_at,
            "Agenda": AGENDA,
            "AgendaSource": "scheduled",
            **_tokens(),
        },
    )


def _lines(deployment, call_id: str) -> None:
    now = datetime.now(UTC).isoformat()
    for number, (speaker, text) in enumerate(LINES):
        _put(
            deployment,
            {
                "EventType": "ADD_TRANSCRIPT_SEGMENT",
                "CallId": call_id,
                "Channel": "CALLER" if speaker == "Ana" else "AGENT",
                "SegmentId": f"{call_id}-s{number}",
                "StartTime": number * 6.0,
                "EndTime": number * 6.0 + 5.0,
                "Transcript": text,
                "IsPartial": False,
                "CreatedAt": now,
                "UpdatedAt": now,
                "Speaker": speaker,
                **_tokens(),
            },
        )


def _url(app_url: str, path: str) -> str:
    return f"{app_url.rstrip('/')}/#{path}"


def _meeting_path(call_id: str, base: str = "/calls") -> str:
    return f"{base}/{urllib.parse.quote(call_id, safe='')}"


def _signed_in(browser, app_url: str, user, path: str, **context_args):
    context = ui_browser.new_context(browser, viewport={"width": 1440, "height": 900}, **context_args)
    page = context.new_page()
    page.goto(_url(app_url, path))
    page.get_by_label(re.compile("^(Username|Email)$")).first.fill(user.username)
    page.get_by_label("Password", exact=True).fill(user.password)
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_load_state("networkidle")
    return context, page


def _wait_line(page, text: str) -> bool:
    try:
        page.get_by_text(text).first.wait_for(state="attached", timeout=PAGE_WAIT_MS)
        return True
    except Exception:  # noqa: BLE001 - reported as not shown
        return False


def _selected_tab(page) -> str:
    return page.locator("[role='tab'][aria-selected='true']").first.inner_text().strip()


def _share_as_owner(page, users, seen: dict[str, Any]) -> None:
    page.get_by_role("button", name="Share", exact=True).first.click()
    dialog = page.get_by_role("dialog").filter(has_text="Add Users").first
    dialog.wait_for(state="visible", timeout=PAGE_WAIT_MS)
    page.wait_for_timeout(2500)
    seen["share_says_access"] = "Only its owner and Admins can share it further" in dialog.inner_text()
    field = dialog.get_by_role("textbox", name="Email addresses to share with")
    field.fill(users["cohost"].username)
    field.press("Enter")
    page.wait_for_timeout(500)
    seen["enter_added"] = (
        dialog.get_by_text(users["cohost"].username).count() >= 1 and field.input_value() == ""
    )
    field.fill(users["participant"].username)
    dialog.get_by_role("button", name="Submit").click()
    notice = page.get_by_test_id("meeting-share-notice")
    try:
        notice.wait_for(state="visible", timeout=PAGE_WAIT_MS)
        seen["share_notice"] = notice.inner_text().strip()
    except Exception:  # noqa: BLE001 - reported as no notice
        seen["share_notice"] = ""
    seen["share_dialog_closed"] = not dialog.is_visible()


def _cohost(browser, app_url, users, call_id, seen: dict[str, Any]) -> None:
    context, page = _signed_in(browser, app_url, users["cohost"], _meeting_path(call_id))
    try:
        seen["cohost_line"] = _wait_line(page, LINES[0][1])
        page.wait_for_timeout(2000)
        seen["cohost_share_button"] = page.get_by_role("button", name="Share", exact=True).count() > 0
        seen["cohost_download_button"] = page.get_by_role("button", name="Download").count() > 0
        page.get_by_role("button", name="More actions").first.click()
        seen["cohost_more_items"] = [i.inner_text().strip() for i in page.get_by_role("menuitem").all()]
        page.keyboard.press("Escape")
    finally:
        context.close()


def _participant(browser, app_url, users, call_id, seen: dict[str, Any], key: str) -> None:
    context, page = _signed_in(browser, app_url, users["participant"], _meeting_path(call_id))
    try:
        page.goto(_url(app_url, _meeting_path(call_id)))
        seen[f"{key}_line"] = _wait_line(page, LINES[0][1])
        page.wait_for_timeout(1500)
        seen[f"{key}_path"] = urllib.parse.unquote(page.evaluate("() => window.location.hash"))
        seen[f"{key}_tab"] = _selected_tab(page)
    finally:
        context.close()


def _keyboard_and_theme(page, app_url: str, call_id: str, seen: dict[str, Any]) -> None:
    page.reload()
    page.wait_for_timeout(5000)
    page.keyboard.press("Tab")
    seen["first_tab_stop"] = page.evaluate("() => document.activeElement && document.activeElement.textContent")
    page.keyboard.press("Enter")
    seen["skip_focus"] = page.evaluate(
        "() => { const e = document.activeElement; return e ? (e.tagName.toLowerCase() === 'main' "
        "|| !!e.closest('main')) : false; }"
    )
    if page.locator("iframe.meeting-assistant-chat").count():
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        page.keyboard.press("/")
        page.wait_for_timeout(1500)
        seen["slash_focus"] = page.evaluate(
            "() => { const f = document.querySelector('iframe.meeting-assistant-chat');"
            " return document.activeElement === f && f.contentDocument.activeElement?.id === 'messageInput'; }"
        )
    menu = page.get_by_role("button", name=re.compile(r"\(user\)$"))
    menu.first.click()
    page.get_by_role("menuitemcheckbox", name="Dark").first.click()
    page.wait_for_timeout(800)
    seen["dark_after_choice"] = page.evaluate("() => document.body.classList.contains('awsui-dark-mode')")
    page.reload()
    page.wait_for_timeout(4000)
    seen["dark_after_reload"] = page.evaluate("() => document.body.classList.contains('awsui-dark-mode')")
    menu.first.click()
    page.get_by_role("menuitemcheckbox", name="System").first.click()
    page.wait_for_timeout(800)
    # The browser here prefers light.
    seen["dark_after_system"] = page.evaluate("() => document.body.classList.contains('awsui-dark-mode')")


def run_probe(stack_name: str, region: str | None = None) -> dict:
    """Run the scenario and report what it observed."""
    from playwright.sync_api import sync_playwright  # pylint: disable=import-outside-toplevel

    deployment = probe.Deployment.find(stack_name, region)
    stamp = datetime.now(UTC).strftime("%Y%m%dt%H%M%S")
    users = dict(zip([label for label, _ in ACCOUNTS], probe.create_role_users(deployment, stamp, ACCOUNTS)))
    call_id = f"integ-test-page-roles-{stamp}"
    created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    meeting_cleanup.track(call_id)
    app_url = deployment.outputs["ApplicationCloudfrontEndpoint"]
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    seen: dict[str, Any] = {"call_id": call_id}
    try:
        _start(deployment, call_id, users["owner"].username, created_at)
        found = wait_for(
            lambda: read_meeting(ddb, table, call_id), timeout=MEETING_RECORD_TIMEOUT_S, interval=3.0
        )
        if not found:
            raise RuntimeError(f"meeting {call_id} was not created")
        _lines(deployment, call_id)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                context, page = _signed_in(
                    browser, app_url, users["owner"], _meeting_path(call_id), color_scheme="light"
                )
                seen["owner_line"] = _wait_line(page, LINES[0][1])
                page.wait_for_timeout(2000)
                seen["welcome_on_meeting_page"] = page.get_by_text(WELCOME, exact=True).count()
                seen["live_agenda_part"] = page.locator(
                    "[data-testid='live-preparation-strip'] [data-part='agenda']"
                ).count()
                _share_as_owner(page, users, seen)
                _keyboard_and_theme(page, app_url, call_id, seen)
                page.goto(_url(app_url, "/calls"))
                try:
                    page.get_by_text(WELCOME, exact=True).first.wait_for(timeout=PAGE_WAIT_MS)
                    seen["welcome_on_meeting_list"] = True
                except Exception:  # noqa: BLE001 - reported as not shown
                    seen["welcome_on_meeting_list"] = False
                context.close()
                _cohost(browser, app_url, users, call_id, seen)
                _participant(browser, app_url, users, call_id, seen, "participant_live")
                _put(deployment, {"EventType": "END", "CallId": call_id, **_tokens()})
                time.sleep(10)
                context, page = _signed_in(browser, app_url, users["owner"], _meeting_path(call_id))
                page.wait_for_timeout(5000)
                seen["owner_ended_tab"] = _selected_tab(page)
                seen["ended_summary_agenda"] = page.get_by_text("Pricing tiers", exact=True).first.is_visible()
                page.get_by_role("tab", name=re.compile("^Transcript")).first.click()
                page.wait_for_timeout(2000)
                seen["ended_transcript_agenda"] = page.locator(
                    "[data-testid='agenda-collapsible'], [data-testid='live-preparation-strip']"
                ).count()
                context.close()
                _participant(browser, app_url, users, call_id, seen, "participant_ended")
            finally:
                browser.close()
    finally:
        meeting_cleanup.delete_meeting(
            deployment.stack_name, call_id, session=deployment.session, created_at=created_at
        )
        seen["users_left"] = probe.delete_role_users(deployment, list(users.values()))
    return seen
