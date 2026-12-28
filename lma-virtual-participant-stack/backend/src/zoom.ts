import { Page, ConsoleMessage, ElementHandle } from 'playwright-core';
import { noteMeetingJoined } from './meeting-phase.js';
import { LEAVE_PLANS, leaveByClicking } from './meeting-leave.js';
import { ALONE_HOLD_MS, AloneDebounce } from './alone-debounce.js';
import { FirstAttendeeWait } from './first-attendee-wait.js';
import {
    decideZoomCounterAction,
    ZOOM_COUNTER_POLL_MS,
    ZOOM_END_DIALOG_PHRASES,
    zoomEndDialogReason,
    type ZoomCounterReading,
    type ZoomCounterState,
} from './end-signals.js';
import { participantsActiveWithin } from './meeting-liveness.js';
import { details, matchesEndCommand, matchesChatCommand, exitMessagesFor, ExitInfo, MeetingInitOptions } from './details.js';
import { recordTranscriptionPause } from './transcription-pause.js';
import { transcriptionService } from './scribe.js';
import { voiceAssistant } from './voice-assistant.js';
import { applyAssistantChatCommand, parseAssistantChatCommand } from './assistant-toggles.js';
import { chatHelpMessages } from './chat-help.js';
import { attachMeetingConsent, meetingConsent } from './consent-runtime.js';
import { anyVisible, captureMeetingPanels, clickFirstVisible } from './consent-evidence.js';
import { AsyncLock } from './teams-chat-pane.js';
import { readZoomParticipantsInPage, ZOOM_PARTICIPANTS_SELECTORS, ZoomParticipantsPane } from './zoom-participants-pane.js';
import { parseChatQuestion, startChatAnswer } from './chat-ask.js';
import { LATE_ATTACHMENT_WINDOW_MS, noteSentChat } from './meeting-chat.js';
import { meetingChat } from './meeting-chat-runtime.js';
import { chatAddressing } from './chat-addressing.js';
import {
    readZoomChatInPage,
    ZOOM_CHAT_SELECTORS,
    ZoomChatPanelKeeper,
    zoomChatAttachments,
    zoomChatPanelStateInPage,
    type ZoomChatPanelState,
    type ZoomChatRaw,
} from './zoom-chat-page.js';
import { captureChatAttachmentsSetting, type IncomingChatAttachment } from './chat-attachments.js';
import { downloadFetcher, pageBlobFetcher } from './chat-attachments-page.js';
import { dismissZoomOverlaysInPage, ZOOM_OVERLAY_SPEC, zoomOverlayCheckDelayMs } from './zoom-overlays.js';
import { simliAvatar } from './simli-avatar.js';
import {
    findElementWithFallback,
    isResolverEnabled,
    scrollIntoViewAndClick,
    classifyJoinState,
} from './ai-dom-resolver.js';
import { startDialogWatchdog } from './dialog-watchdog.js';
import { gotoMeetingPage, MEETING_HOST_PATTERNS } from './meeting-navigation.js';
import { zoomPasswordKind, zoomWebJoinUrl } from './meeting-password.js';
import { isZoomGovOrigin } from './meeting-clouds.js';
import { applyZoomPersonalLink, zoomSaysMeetingDoesNotExist } from './zoom-join-link.js';
import { humanClick, humanType } from './prejoin-actions.js';
import {
    fetchZoomCredentials,
    loginToZoom,
    dismissPostLoginInterstitials,
    gotoZoomSignin,
} from './zoom-login.js';
import { createLogger } from './logger.js';

const log = createLogger('zoom');

/**
 * How long the user has to enter the meeting passcode in the live view when
 * Zoom did not accept the pwd value of a join link. The same five minutes the
 * manual sign-in prompt gives.
 */
const PASSCODE_PROMPT_TIMEOUT_SECONDS = 300;

/** How often the chat list is read. */
const ZOOM_CHAT_POLL_MS = 1500;
/** Rows on screen this long after the chat list is first found were there before the VP listened. */
const ZOOM_CHAT_BASELINE_SETTLE_MS = 2000;

// Zoom's audio/video toggles use SVG icons inside a clickable <button>.
// SVGs aren't reliable click targets, so we walk up to the nearest
// clickable ancestor before clicking.
async function clickClickableAncestor(element: ElementHandle<Element>): Promise<void> {
    await element.evaluate((el) => {
        const target = (el.closest('button, [role="button"], a') as HTMLElement | null) || (el as HTMLElement);
        target.scrollIntoView({ block: 'center', inline: 'center' });
        target.click();
    });
}

// Run a page.evaluate with a wall-clock timeout. A CDP evaluate can hang
// indefinitely (page mid-navigation, execution context destroyed, renderer
// under load) — observed freezing the whole join sequence at the post-join
// popup-handler install, so the VP joined the room but never opened chat /
// posted the intro / went ACTIVE. On timeout this resolves to `fallback`
// (default undefined) and logs, so the join sequence keeps moving rather than
// blocking forever. Use for non-critical setup evaluates in the join path.
async function safeEvaluate<T>(
    page: Page,
    label: string,
    fn: () => T | Promise<T>,
    ms = 8000,
    fallback?: T,
): Promise<T | undefined> {
    let to: NodeJS.Timeout | undefined;
    try {
        return await Promise.race<T>([
            page.evaluate(fn),
            new Promise<T>((_, reject) => {
                to = setTimeout(() => reject(new Error(`evaluate "${label}" timed out after ${ms}ms`)), ms);
            }),
        ]);
    } catch (e: any) {
        log.warn(`[zoom] safeEvaluate(${label}) failed/timed out: ${e?.message || e}`);
        return fallback;
    } finally {
        if (to) clearTimeout(to);
    }
}

/**
 * Split a Zoom chat row's aria-label into its sender and the message text.
 *
 * Zoom's chat aria-label has two observed shapes:
 *   colon form:     "<sender> to <recipient>: <text>"
 *   timestamp form: "<sender> to <recipient>, HH:MM AM, <text>"
 * (Zoom shipped the timestamp form during 2026; older clients still produce the
 * colon form.) Match either, but always anchor on the literal
 * "<sender> to <recipient>" prefix so punctuation inside the message is not
 * mistaken for the boundary. A label in neither shape is returned whole as the
 * body, with no sender.
 */
export function splitZoomChatLabel(label: string): { sender: string | null; body: string } {
    const { sender, body } = parseZoomChatLabel(label);
    return { sender, body };
}

/** A Zoom chat row's aria-label, read in full: see splitZoomChatLabel for the shapes. */
export interface ZoomChatLabel {
    sender: string | null;
    /** The "<recipient>" of "<sender> to <recipient>", or null when the label has neither shape. */
    recipient: string | null;
    body: string;
    /** The "HH:MM AM" of the timestamp form, or null. */
    time: string | null;
}

export function parseZoomChatLabel(label: string): ZoomChatLabel {
    // The sender may hold one comma, as a directory-style "Strahan, Bob"
    // does, so the prefix is not looked for inside the message text.
    const match = label.match(
        /^([^,:]+(?:,[^,:]+)?)\s+to\s+([^,:]+?)(?:\s*:\s*|,\s*(\d{1,2}:\d{2}(?:\s*[AP]M)?)\s*,\s*)/i,
    );
    return {
        sender: match?.[1]?.trim() || null,
        recipient: match?.[2]?.trim() || null,
        body: match ? label.slice(match[0].length) : label,
        time: match?.[3]?.trim() || null,
    };
}

/**
 * Who a Zoom chat message went to: everyone when the recipient reads as
 * "Everyone" (in any of the forms Zoom shows it), or as "Meeting Group Chat",
 * the everyone-recipient of a meeting whose chat continues in a Team Chat group
 * chat; privately otherwise ("to You", "to <name>", a "(Direct Message)" or
 * "(Privately)" mark); and unknown when the label showed no recipient. English
 * labels only: in another language the label is in neither shape and the
 * recipient is unknown, and the meeting chat capture does not add a message
 * whose recipient is unknown.
 */
export function zoomChatAudience(recipient: string | null): 'everyone' | 'direct' | undefined {
    if (!recipient) return undefined;
    if (/privately|direct message/i.test(recipient)) return 'direct';
    return /^(everyone|meeting group chat)\b/i.test(recipient) ? 'everyone' : 'direct';
}

export default class Zoom {
    // Resolved by the message handler ("LMA END"), the attendee-change handler
    // ("only attendee left"), or anywhere else that wants to end the meeting
    // explicitly. The wait-for-meeting-end Promise.race below listens for it.
    // Using an in-process signal — instead of the legacy `page.goto('about:blank')`
    // hack — keeps the Chromium tab on the meeting URL until the cleanup chain
    // in index.ts is ready to close the browser, which avoids orphaning the
    // exposed-function callback that initiated the end and lets profile-store
    // run to completion.
    private endRequested: Promise<ExitInfo>;
    private requestEnd: (info: ExitInfo) => void = () => {};
    // Stops the in-meeting notice dismisser (startOverlayDismisser).
    private stopOverlayDismisser: () => void = () => {};

    constructor() {
        this.endRequested = new Promise<ExitInfo>((resolve) => {
            this.requestEnd = resolve;
        });
    }

    /**
     * Backwards-compat wrapper used by the SVG audio/video toggle paths that
     * need to know WHICH selector matched (mute vs unmute, on vs off).
     * Tries each primary selector in order with retry, then falls back to AI
     * resolution if all primaries miss.
     */
    private async waitForButtonWithRetry(
        page: Page,
        selectors: string[],
        step: string,
        intent: string,
        maxRetries: number = 10,
        delayMs: number = 500,
    ): Promise<{ element: ElementHandle<Element>; selector: string } | null> {
        const result = await findElementWithFallback(
            page,
            selectors,
            { intent, platform: 'ZOOM', step },
            { maxRetries, delayMs },
        );
        if (!result) {
            log.warn(`Failed to resolve ${step} after retries (primaries: ${selectors.join(', ')})`);
            return null;
        }
        log.info(`Resolved ${step} via ${result.source}: ${result.selector}`);
        return { element: result.element, selector: result.selector };
    }

    // The AI-driven dialog watchdog logic is shared across all platform
    // handlers and lives in dialog-watchdog.ts. This thin wrapper preserves
    // the per-instance call signature and lets us also start the watchdog
    // before the join completes (so verification / consent dialogs that
    // block the prejoin/waiting-room are caught and escalated to MANUAL).
    private startUnknownDialogWatchdog(page: Page): void {
        startDialogWatchdog(page, {
            platform: 'ZOOM',
            // A removal or end notice the watchdog read is this meeting's end.
            onMeetingOver: (reason) => {
                details.start = false;
                this.requestEnd({ reason, trigger: 'dialog-watchdog' });
            },
        });
    }

    /**
     * Wait for the Zoom prejoin form to settle before we fill it. After a
     * manual sign-in (e.g. the user solved a reCAPTCHA in VNC), Zoom bounces
     * the page through several redirects (app.zoom.us/signin → /wc/<id>/join)
     * and re-renders the prejoin form more than once. Filling the passcode
     * into a transient form that then re-mounts silently loses the input and
     * the VP sits unadmitted until timeout. Poll until a prejoin control
     * (passcode, name, or Join button) is visible AND the URL has been stable
     * briefly. Returns true if a prejoin control appeared, false on timeout.
     */
    private async waitForPrejoinReady(page: Page, timeoutMs = 30000): Promise<boolean> {
        const deadline = Date.now() + timeoutMs;
        let lastUrl = '';
        let stableSince = Date.now();
        while (Date.now() < deadline) {
            let url = lastUrl;
            try {
                url = page.url();
            } catch {
                await new Promise((r) => setTimeout(r, 300));
                continue;
            }
            if (url !== lastUrl) {
                lastUrl = url;
                stableSince = Date.now();
            }
            // A prejoin control present + URL stable for ~1.2s = settled.
            const hasControl = await page
                .evaluate(() => {
                    const sels = [
                        '#input-for-pwd',
                        '#input-for-name',
                        'button.preview-join-button',
                        'button.zm-btn.preview-join-button',
                    ];
                    for (const s of sels) {
                        const el = document.querySelector(s) as HTMLElement | null;
                        if (el) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return true;
                        }
                    }
                    // Already in-meeting? Any in-meeting chrome counts as
                    // "ready" (no prejoin to wait for).
                    return !!document.querySelector(
                        '.video-avatar__avatar, [class*="footer-button"], footer.footer, [class*="meeting-client"]',
                    );
                })
                .catch(() => false);
            if (hasControl && Date.now() - stableSince > 1200) {
                log.info(`[zoom] prejoin settled at ${url}`);
                return true;
            }
            await new Promise((r) => setTimeout(r, 300));
        }
        log.warn(`[zoom] prejoin did not settle within ${timeoutMs}ms (at ${(() => { try { return page.url(); } catch { return '?'; } })()}); proceeding anyway`);
        return false;
    }

    /**
     * Robust "are we inside the meeting?" check. Zoom's web client UI changes
     * its class names across versions, so relying on a single selector (the
     * old `.video-avatar__avatar`) is fragile — when Zoom Workplace stopped
     * rendering that exact class, the VP joined but the admission poll never
     * saw it and sat at "Waiting." forever. Check a broad set of in-meeting
     * signals (footer toolbar, leave/audio/video controls, participants/chat
     * buttons, the speaker/gallery video containers) AND that prejoin controls
     * are gone. Any positive in-meeting signal counts.
     */
    /**
     * End the join when Zoom shows that the meeting does not exist (an
     * invalid meeting ID, error 3001). A personal meeting link whose name
     * Zoom does not know still resolves to a meeting number, so this is where
     * such a link is found out. Throws the error the missing name field
     * already throws, which the container reports as "Invalid meeting ID"
     * (`error:meeting-not-found`).
     */
    private async throwIfMeetingDoesNotExist(page: Page): Promise<void> {
        const text = await page
            .evaluate(() => (document.body?.innerText || '').slice(0, 20000))
            .catch(() => '');
        if (zoomSaysMeetingDoesNotExist(text)) {
            log.warn('[zoom] Zoom says the meeting does not exist.');
            throw new Error('Meeting not found or invalid meeting ID');
        }
    }

    private async isInMeeting(page: Page): Promise<boolean> {
        return page
            .evaluate(() => {
                // Still on prejoin? Then definitely not in-meeting.
                const onPrejoin =
                    document.querySelector('#input-for-pwd') ||
                    document.querySelector('button.preview-join-button, button.zm-btn.preview-join-button');
                if (onPrejoin) return false;

                const visible = (sel: string): boolean => {
                    const el = document.querySelector(sel) as HTMLElement | null;
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const inMeetingSignals = [
                    '.video-avatar__avatar',                 // legacy avatar tile
                    'footer.footer',                          // meeting footer bar
                    '[class*="footer-button"]',               // any footer control
                    '#foot-bar',
                    'button[aria-label*="audio" i]',          // mute/unmute
                    'button[aria-label*="mute" i]',
                    'button[aria-label*="video" i]',          // start/stop video
                    'button[aria-label*="participant" i]',    // participants panel
                    'button[aria-label*="chat" i]',           // chat panel
                    'button[aria-label*="leave" i]',          // leave button
                    'button[aria-label*="End" i]',
                    '[class*="meeting-client"]',
                    '[class*="speaker-view"]',
                    '[class*="gallery-video"]',
                    '[class*="sharee-container"]',
                ];
                return inMeetingSignals.some(visible);
            })
            .catch(() => false);
    }

    /** True once we've left the prejoin screen (join/passcode controls gone,
     *  or any in-meeting signal present). */
    private async hasLeftPrejoin(page: Page): Promise<boolean> {
        // Bailing out to a NON-MEETING page also removes the prejoin controls, so
        // "controls are gone" alone is not evidence of a successful join. Zoom
        // bounced a VP to app.zoom.us/signin (with reCAPTCHA) and this returned
        // true, so the VP reported ACTIVE and transcribed silence for the whole
        // meeting. Treat leaving the /wc/ web-client path as a failure, not a join.
        const url = page.url();
        if (/\/signin|\/oauth|\/postattendee|\/leave|recaptcha/i.test(url)) {
            return false;
        }
        return page
            .evaluate(() => {
                const join = document.querySelector('button.preview-join-button, button.zm-btn.preview-join-button');
                const pwd = document.querySelector('#input-for-pwd');
                const inMeeting = !!document.querySelector(
                    '[class*="footer-button"], footer.footer, [class*="meeting-client"]',
                );
                if (inMeeting) return true;
                // Controls gone AND still on a web-client page: treat as left.
                return !join && !pwd;
            })
            .catch(() => false);
    }

    /**
     * True when Zoom has redirected us off the meeting web client entirely
     * (sign-in wall, OAuth, post-attendee, or a reCAPTCHA challenge).
     *
     * This is a hard failure: the VP is not in the meeting and never will be
     * without human intervention, so it must not report ACTIVE.
     */
    private isOffMeetingPage(page: Page): boolean {
        return /\/signin|\/oauth|\/postattendee|recaptcha/i.test(page.url());
    }

    /**
     * After admission, make sure the in-meeting camera is actually ON when the
     * Simli avatar is connected. The prejoin "turn video on" toggle frequently
     * does NOT survive the transition into the meeting — Zoom resets the camera
     * on admission (especially after a waiting room or a slow join), so the VP
     * lands in-meeting with video OFF and the avatar never shows. The prejoin
     * state can't be trusted; the only reliable signal is the in-meeting toolbar
     * itself. Poll the in-meeting video control, and if it reads "Start Video"
     * (camera off), click it to turn the avatar camera on. Re-checks for a while
     * because the toolbar takes a moment to render after admission, and Zoom can
     * flip the state again as media pipelines settle. Best-effort and silent on
     * failure — video is not worth failing a joined meeting over.
     */
    // Read the in-meeting camera state. Zoom's toolbar has SEVERAL buttons
    // whose aria-label contains "video" (Start/Stop Video, video settings
    // caret, "View" layout, etc.), so matching the first one misreads the
    // state. Scan ALL candidate controls and look for the specific
    // "start/stop ... video" verb (svg-class fallback). The first call dumps
    // the real candidate markup to the logs once. Returns 'off' | 'on' | 'unknown'.
    private videoCandidatesLogged = false;
    private async readInMeetingVideoState(page: Page): Promise<'off' | 'on' | 'unknown'> {
        const doLog = !this.videoCandidatesLogged;
        this.videoCandidatesLogged = true;
        return page
            .evaluate((logIt: boolean) => {
                const btns = Array.from(
                    document.querySelectorAll('button[aria-label], [role="button"][aria-label]'),
                ) as HTMLElement[];
                const cands = btns
                    .map((b) => ({
                        label: (b.getAttribute('aria-label') || '').toLowerCase(),
                        cls: (b.className?.toString?.() || '').toLowerCase(),
                        html: (b.querySelector('svg')?.getAttribute('class') || '').toLowerCase(),
                    }))
                    .filter((c) => c.label.includes('video') || c.html.includes('video'));
                if (logIt && cands.length) {
                    console.log('[LMA] video-button candidates: ' + JSON.stringify(cands.slice(0, 6)));
                }
                for (const c of cands) {
                    if (/start[\s\w]*video/.test(c.label)) return 'off';
                    if (/stop[\s\w]*video/.test(c.label)) return 'on';
                }
                for (const c of cands) {
                    if (c.html.includes('videooff') || c.html.includes('video-off')) return 'off';
                    if (c.html.includes('videoon') || c.html.includes('video-on')) return 'on';
                }
                return 'unknown';
            }, doLog)
            .catch(() => 'unknown' as const);
    }

    // Click Zoom's in-meeting "Start Video" control once (avatar camera on).
    private async clickStartVideo(page: Page): Promise<void> {
        const found = await findElementWithFallback(
            page,
            ['button[aria-label*="start my video" i]', 'button[aria-label*="start video" i]'],
            {
                intent: 'Zoom in-meeting toolbar button that turns the camera ON (its label says "Start Video" / "start my video"). NOT video settings, NOT the layout/View button.',
                platform: 'ZOOM',
                step: 'zoom.meeting.startVideo',
            },
            { maxRetries: 3, delayMs: 500 },
        );
        if (found) {
            await humanClick(page, found.element);
            await simliAvatar.connectStreamToMeetingPage(page).catch(() => null);
        } else {
            log.warn('[zoom] Could not locate a Start Video control this attempt.');
        }
    }

    // Initial post-admission confirmation that the avatar camera is on.
    // Only ever clicks on a CONFIDENT 'off' reading — never on 'unknown'. An
    // earlier version clicked on 'unknown' too, which (when our heuristic
    // couldn't read the toolbar) blindly toggled the VP's own video and
    // shuffled the Zoom layout, breaking the attendee-counter / speaker-tile
    // DOM the monitors depend on. On cloakbrowser the camera reliably stays on
    // after the prejoin toggle, so a confident-only check is sufficient.
    private async ensureInMeetingVideoOn(page: Page): Promise<void> {
        if (!simliAvatar.isConnected()) return;
        const deadline = Date.now() + 12000;
        let clicks = 0;
        while (Date.now() < deadline) {
            const state = await this.readInMeetingVideoState(page);
            if (state === 'on') {
                log.info('[zoom] In-meeting video is ON (avatar camera active).');
                return;
            }
            if (state === 'off' && clicks < 2) {
                clicks += 1;
                log.info(`[zoom] In-meeting video is OFF with avatar connected — clicking Start Video (attempt ${clicks}).`);
                await this.clickStartVideo(page);
                await new Promise((r) => setTimeout(r, 2000));
                continue;
            }
            // 'unknown' → do NOT click (can't confirm off; a blind click would
            // toggle video off and disrupt the meeting layout). Just wait.
            await new Promise((r) => setTimeout(r, 1000));
        }
    }

    /**
     * Keep Zoom's own notices off the VP's screen for the whole meeting: the
     * "Introducing My Notes" callout and the hardware-acceleration banner
     * (zoom-overlays.ts). Every few seconds just after joining, then every 15s;
     * best-effort, so a failed or hung check never affects the meeting.
     */
    private startOverlayDismisser(page: Page): void {
        const joinedAt = Date.now();
        let stopped = false;
        let timer: NodeJS.Timeout | undefined;
        // Each distinct miss or failure is logged once, not on every check.
        const reported = new Set<string>();
        const reportOnce = (line: string): void => {
            if (reported.has(line) || reported.size >= 50) return;
            reported.add(line);
            log.info(line);
        };
        const tick = async (): Promise<void> => {
            if (stopped || page.isClosed()) return;
            // Bounded like safeEvaluate: a CDP evaluate can hang, and the next
            // check must still be scheduled.
            let to: NodeJS.Timeout | undefined;
            try {
                const result = await Promise.race([
                    page.evaluate(dismissZoomOverlaysInPage, ZOOM_OVERLAY_SPEC),
                    new Promise<never>((_, reject) => {
                        to = setTimeout(() => reject(new Error('timed out after 5000ms')), 5000);
                    }),
                ]);
                for (const d of result.dismissed) {
                    log.info(`[zoom-overlays] dismissed a Zoom notice ("${d.notice}") with "${d.button}"`);
                }
                for (const m of result.missed) {
                    reportOnce(`[zoom-overlays] Zoom notice left on screen ("${m.notice}"); controls near it: ${m.controls}`);
                }
            } catch (err: any) {
                if (!page.isClosed()) reportOnce(`[zoom-overlays] check failed: ${err?.message ?? err}`);
            } finally {
                if (to) clearTimeout(to);
            }
            if (!stopped && !page.isClosed()) {
                timer = setTimeout(tick, zoomOverlayCheckDelayMs(Date.now() - joinedAt));
            }
        };
        timer = setTimeout(tick, 1000);
        this.stopOverlayDismisser = () => {
            stopped = true;
            if (timer) clearTimeout(timer);
        };
    }

    /**
     * Long-running camera watchdog. Zoom's web client periodically throws
     * "Something went wrong" and turns the VP's camera OFF mid-meeting
     * (observed on 2-vCPU hosts under encoder pressure, and intermittently
     * elsewhere) — the avatar then disappears even though the Simli session +
     * loopback bridge stay perfectly healthy (canvas keeps drawing, bridge
     * stays connected). The fix is the same thing a human does in VNC:
     * re-click "Start Video". This polls every ~10s and, whenever Simli is
     * connected but the in-meeting camera reads OFF, re-starts it. Cheap (one
     * DOM scan per tick) and best-effort; runs until the page closes. This is
     * the Zoom-UI counterpart to Simli's own session reconnect watchdog —
     * Simli self-heals its session; this self-heals Zoom's camera toggle.
     */
    private startCameraWatchdog(page: Page): void {
        if (!simliAvatar.isSimliEnabled()) return;
        const POLL_MS = 10_000;
        let consecutiveOff = 0;
        const timer = setInterval(async () => {
            if (page.isClosed()) {
                clearInterval(timer);
                return;
            }
            if (!simliAvatar.isConnected()) return;
            try {
                const state = await this.readInMeetingVideoState(page);
                if (state === 'off') {
                    // Require two consecutive confident 'off' reads before
                    // acting, so a transient toolbar re-render can't trigger a
                    // spurious click that would disrupt the meeting layout.
                    consecutiveOff += 1;
                    if (consecutiveOff >= 2) {
                        log.warn('[camera-watchdog] in-meeting video OFF (x2) with avatar connected — re-clicking Start Video');
                        await this.clickStartVideo(page);
                        consecutiveOff = 0;
                    }
                } else {
                    consecutiveOff = 0;
                }
            } catch (err) {
                /* transient; try next tick */
            }
        }, POLL_MS);
    }

    /** True when the chat panel's message input is present and visible. */
    private async chatInputVisible(page: Page): Promise<boolean> {
        return page
            .evaluate(() => {
                const el = document.querySelector(
                    'p[data-placeholder="Type message here ..."], div[contenteditable="true"][aria-label*="message" i]',
                ) as HTMLElement | null;
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            })
            .catch(() => false);
    }

    /**
     * Open the in-meeting chat panel — idempotently. Zoom's toolbar button is a
     * TOGGLE: when the panel is open its aria-label flips to "close the chat
     * panel", so a naive "click the chat button" (especially via AI fallback,
     * which resolves whatever chat-ish button exists) will CLOSE an already-open
     * panel. We therefore (a) no-op if the input is already visible, and (b)
     * only ever click a button whose label is specifically "open the chat
     * panel" — never a "close" button. One click is enough on cloakbrowser's
     * Chromium; no verify-retry loop (that loop caused an open/close war).
     * The label is matched as a prefix: with unread messages Zoom appends
     * " 2 unread messages" to it.
     */
    private async openChatPanel(page: Page): Promise<boolean> {
        // Idempotent: if the chat input is already visible the panel is open —
        // do NOT click (the toolbar button is a toggle; clicking would close it).
        if (await this.chatInputVisible(page)) {
            return true;
        }
        // Otherwise locate and click the chat toolbar button ONCE (matches the
        // proven base behavior — findElementWithFallback finds it on the primary
        // selector, or via AI when Zoom renames it). No retry loop: the loop is
        // what caused the open/close toggle war when AI resolved a "close"
        // button on an already-open panel. The pre-check above prevents that.
        const chatButtonResult = await findElementWithFallback(
            page,
            [ZOOM_CHAT_SELECTORS.openButton],
            {
                intent: 'Zoom toolbar button that OPENS the in-meeting chat panel (label "open the chat panel"). Not the close button.',
                platform: 'ZOOM',
                step: 'zoom.join.chatButton',
            },
            { maxRetries: 10, delayMs: 500 },
        );
        if (!chatButtonResult) {
            log.warn('Could not locate chat panel button — continuing without chat');
            return false;
        }
        log.info('Opening chat panel.');
        await humanClick(page, chatButtonResult.element);
        // brief settle for the panel to render its input
        const until = Date.now() + 3000;
        while (Date.now() < until) {
            if (await this.chatInputVisible(page)) return true;
            await new Promise((r) => setTimeout(r, 300));
        }
        return this.chatInputVisible(page);
    }

    /**
     * Held by each post and each set of consent evidence screenshots, so they
     * never act on the chat at the same time, and so the participants pane is
     * never opened for the participant list while either is in progress
     * (ZoomParticipantsPane.readRoster skips its turn then).
     */
    private readonly chatLock = new AsyncLock();

    /** Posts chat messages; true when every one was entered and sent. Never throws. */
    private async sendMessages(page: Page, messages: string[]): Promise<boolean> {
        // So the meeting chat capture knows these when it reads them back.
        noteSentChat(messages);
        try {
            return await this.chatLock.run(() => this.sendMessagesNow(page, messages));
        } catch (e) {
            log.warn('sendMessages failed (non-fatal — VP remains in meeting):', e);
            return false;
        }
    }

    private async sendMessagesNow(page: Page, messages: string[]): Promise<boolean> {
        // Make sure the panel is open, but never toggle a panel that's already
        // open (see openChatPanel — the toolbar button is a toggle).
        if (!(await this.chatInputVisible(page))) {
            await this.openChatPanel(page);
        }
        // openChatPanel already confirmed the input is visible, so this resolves
        // on the first primary try in the common case — keep the retry budget
        // small so we don't add seconds before posting the intro.
        const found = await findElementWithFallback(
            page,
            ['p[data-placeholder="Type message here ..."]'],
            {
                intent: 'Zoom chat panel message input (contenteditable)',
                platform: 'ZOOM',
                step: 'zoom.chat.input',
            },
            { maxRetries: 4, delayMs: 300 },
        );
        if (!found) {
            log.warn('Could not locate chat message input — aborting sendMessages');
            return false;
        }
        for (const message of messages) {
            // Insert the whole message in ONE shot rather than simulating
            // keystrokes. page.keyboard.type() sends one key at a time over CDP
            // — even with delay:0 a ~250-char intro took ~50s on Zoom's
            // contenteditable. The chat box isn't bot-detected, so we focus the
            // element and use execCommand('insertText'), which fires the proper
            // beforeinput/input events Zoom's editor (ProseMirror) listens for,
            // populating it instantly. Enter still sends.
            const inserted = await found.element.evaluate((el, text) => {
                const node = el as HTMLElement;
                node.focus();
                // Place caret in the editor, then insert the text as a single
                // input event (ProseMirror/contenteditable-friendly).
                try {
                    const sel = window.getSelection();
                    if (sel) {
                        sel.removeAllRanges();
                        const range = document.createRange();
                        range.selectNodeContents(node);
                        range.collapse(false);
                        sel.addRange(range);
                    }
                } catch { /* best-effort caret placement */ }
                // execCommand is deprecated but still the most reliable way to
                // drive a contenteditable's input pipeline synchronously.
                const ok = document.execCommand('insertText', false, text);
                return ok;
            }, message).catch(() => false);
            if (!inserted) {
                // Fallback to keystroke typing if execCommand was blocked.
                await found.element.evaluate((el) => (el as HTMLElement).focus());
                await page.keyboard.type(message, { delay: 0 });
            }
            await page.keyboard.press('Enter');
            await new Promise((r) => setTimeout(r, 50));
        }
        return true;
    }

    /**
     * Leave the meeting with the platform's own Leave control, so the meeting
     * stops listing the VP before the browser closes (meeting-leave.ts).
     */
    public async leaveMeeting(page: Page): Promise<boolean> {
        return leaveByClicking(page, LEAVE_PLANS.ZOOM);
    }

    public async initialize(page: Page, opts: MeetingInitOptions = {}): Promise<ExitInfo> {
        const prepareAvatar = opts.prepareAvatar ?? (async () => {});

        page.on('console', (message: ConsoleMessage) => {
            const type = message.type();
            const text = message.text();

            switch (type) {
                case 'log':
                    log.info(`Browser Log: ${text}`);
                    break; 
                case 'error':
                    log.error(`Browser Error: ${text}`);
                    break;
                case 'info':
                    log.info(`Browser Info: ${text}`);
                    break;
                default:
                    log.info(`Browser ${type}: ${text}`);
            }
        });

        // Add error handlers
        page.on('pageerror', (error: unknown) => {
            log.error('Page Error:', error);
        });

        page.on('crash', () => {
            // Renderer crash (usually OOM). If this happens after we've joined
            // and are sitting in the wait-for-meeting-end race, requestEnd
            // unblocks it cleanly; before join, index.ts's crash latch wins the
            // initialize() race. Either way we never hang on a dead page.
            log.error('Browser Error: page crashed (renderer crash) — ending meeting');
            this.requestEnd({ reason: 'page-closed', trigger: 'renderer-crash' });
        });

        // Push a human-readable sub-step into the JOINING status so the long
        // join span (sign-in → navigate → prejoin → admission → chat) doesn't
        // look frozen in the UI. Best-effort, no-op without a vpId.
        const substep = async (message: string): Promise<void> => {
            if (!details.invite.virtualParticipantId) return;
            try {
                const { createStatusManager } = await import('./status-manager.js');
                await createStatusManager(details.invite.virtualParticipantId).setJoiningSubstep(message);
            } catch {
                /* best-effort progress */
            }
        };

        // Optional: sign in to Zoom first using user-provided credentials.
        // When the user has stored Zoom credentials in LMA Settings, the
        // launching state machine plumbs the secret name into this env var.
        // A signed-in session joins far more reliably (the "We detected
        // you may be a bot. ... sign in to join the meeting" guest block
        // becomes rare) and lets the VP join meetings that disallow guests.
        // A personal meeting link (/my/<name>) does not carry the meeting
        // number the web client is opened with. Zoom's redirect for it does:
        // resolve it first, so a link Zoom does not resolve ends the join
        // here with a clear reason rather than on a page that is not found.
        if (details.invite.zoomPersonalLink) {
            await substep('Looking up the personal meeting link…');
            if (!(await applyZoomPersonalLink(details.invite))) {
                return { reason: 'never-joined', trigger: 'pre-join:zoom-link-unresolved' };
            }
        }

        let zoomCredentialsSecretName = (process.env.ZOOM_CREDENTIALS_SECRET_NAME || '').trim();
        // The stored Zoom account is a zoom.us account, which ZoomGov does
        // not sign in: a ZoomGov meeting is joined as a guest
        // (meeting-clouds.ts; index.ts finds the cloud of a bare meeting
        // number before the join when an account is stored).
        if (zoomCredentialsSecretName && isZoomGovOrigin(details.invite.zoomWebOrigin)) {
            log.info('[zoom] The meeting is on ZoomGov, where the stored zoom.us account does not sign in; joining as a guest.');
            zoomCredentialsSecretName = '';
        }
        let signedInToZoom = false;
        if (zoomCredentialsSecretName) {
            // Phase: SIGNING_IN. Kept distinct from JOINING (below) in the logs
            // because it's the CPU-heavy phase (Bedrock + Zoom SPA hydration) and
            // the one that historically stalls; the Simli avatar is deliberately
            // NOT initialized yet so it doesn't contend for CPU here.
            log.info('[phase] SIGNING_IN — authenticating to Zoom before join');
            log.info(`Zoom credentials provided (secret: ${zoomCredentialsSecretName}); signing in before join.`);
            await substep('Signing in to Zoom…');
            try {
                const creds = await fetchZoomCredentials(zoomCredentialsSecretName);
                const loginResult = await loginToZoom(page, creds);
                if (loginResult.outcome === 'success') {
                    log.info('[zoom] Sign-in succeeded — profile will persist at meeting end');
                    signedInToZoom = true;
                } else if (loginResult.outcome === 'invalid-credentials') {
                    log.error('[zoom] Sign-in failed: invalid credentials');
                    throw new Error('Zoom login failed: invalid credentials');
                } else {
                    // manual-required: user must finish sign-in (CAPTCHA, 2FA,
                    // SSO, or — when the resolver flat-out couldn't find the
                    // form — sign in by hand). Escalate to the UI so we don't
                    // silently degrade to guest join (which joins far less
                    // reliably, and the user explicitly opted into
                    // credentialled login).
                    log.warn(`[zoom] Sign-in needs manual action (reason=${loginResult.manualReason || 'generic'}): ${loginResult.detail || ''} — escalating to user via VNC`);

                    // Build a clean, user-facing message by category. Never
                    // surface internal selector/loop detail (e.g. "action
                    // continue on #js_btn_login did not advance").
                    const manualMessage = (() => {
                        switch (loginResult.manualReason) {
                            case 'captcha':
                                return 'Zoom needs you to sign in manually. Open the LMA viewer and sign in to Zoom again (there is usually no puzzle — it just needs a human-driven sign-in). The participant will join automatically once you\'re signed in. If it keeps asking, open zoom.us/signin in your own browser and sign OUT first — being signed in to the same Zoom account in multiple places at once can cause this.';
                            case 'otp-2fa':
                                return 'Zoom is asking for a one-time / 2FA verification code. Open the LMA viewer and enter the code to finish signing in — the participant will join automatically afterward.';
                            case 'sso':
                                return 'Zoom is redirecting to your single sign-on (SSO) provider. Open the LMA viewer and complete the SSO sign-in — the participant will join automatically afterward.';
                            default:
                                return 'Zoom needs you to finish signing in manually. Open the LMA viewer and complete the Zoom sign-in — the participant will join automatically afterward.';
                        }
                    })();

                    // For a CAPTCHA, reload the sign-in page so the human gets
                    // a clean, fully-rendered form to work with rather than the
                    // half-interacted state the automation left behind.
                    if (loginResult.manualReason === 'captcha') {
                        try {
                            await gotoZoomSignin(page);
                            log.info('[zoom] Reloaded sign-in page for clean manual CAPTCHA sign-in.');
                        } catch (e) {
                            log.warn('[zoom] Could not reload sign-in page for manual login (non-fatal).');
                        }
                    }

                    if (details.invite.virtualParticipantId) {
                        const { createStatusManager } = await import('./status-manager.js');
                        const statusManager = createStatusManager(details.invite.virtualParticipantId);
                        await statusManager.setManualActionRequired(
                            'LOGIN',
                            manualMessage,
                            300,
                        );
                        // Give the user up to 5 minutes to finish the sign-in
                        // by hand. Strict success criterion: a real Zoom auth
                        // cookie ("zm_aid", "_zm_ssid", etc.) must be set.
                        // Cookies are HttpOnly so we can't see them via
                        // `document.cookie` in-page — node-side
                        // `page.cookies()` (CDP `Network.getCookies`) does
                        // return them. Poll every 2s for up to 5 minutes.
                        const SIGN_IN_TIMEOUT_MS = 300_000;
                        const POLL_MS = 2000;
                        // Only post-auth cookies — `cred` and `_zm_mtk_guid`
                        // are unconditionally set by /signin even pre-login,
                        // so they trigger false-positive auth detection.
                        const wantedCookies = new Set(['zm_aid', '_zm_ssid', 'zm_haid']);
                        const deadline = Date.now() + SIGN_IN_TIMEOUT_MS;
                        let signInOK = false;
                        while (Date.now() < deadline) {
                            try {
                                const url = page.url();
                                const onSignin = url.includes('/signin') || url.includes('/sso');
                                if (!onSignin) {
                                    const cookies = await page.context().cookies(['https://zoom.us', 'https://app.zoom.us']);
                                    if (cookies.some((c) => wantedCookies.has(c.name) && c.value)) {
                                        signInOK = true;
                                        break;
                                    }
                                }
                            } catch (pollErr: any) {
                                // page.cookies / page.url can throw if the page
                                // is mid-navigation; that's fine, just keep polling.
                                if (page.isClosed()) break;
                            }
                            await new Promise((r) => setTimeout(r, POLL_MS));
                        }
                        if (signInOK) {
                            signedInToZoom = true;
                            await statusManager.clearManualAction();
                            log.info('[zoom] User completed sign-in via VNC — profile will persist at meeting end');
                        } else {
                            // Don't auto-clear the manual-action banner — let
                            // the user see what happened. Mark as FAILED with
                            // a clear errorMessage so the UI / MCP poller
                            // surfaces the reason instead of silently joining
                            // as guest (which joins far less reliably).
                            log.warn('[zoom] User did not complete sign-in within 5 min — failing rather than joining as guest');
                            await statusManager.setFailed(
                                'Zoom sign-in not completed in time. Open the LMA viewer next time the VP starts and complete the sign-in there. Alternatively, sign in to Zoom on your laptop with this account at least once before launching LMA so the trusted-device cookie is established.',
                            );
                        }
                        if (!signInOK) {
                            // Hard-stop: don't navigate to the meeting URL at
                            // all — a guest join here would be unreliable.
                            throw new Error('Zoom sign-in not completed; aborting join');
                        }
                    }
                }
            } catch (err: any) {
                if (err?.message?.includes('Zoom login failed: invalid credentials')) {
                    throw err;
                }
                if (err?.message?.includes('Zoom sign-in not completed')) {
                    // Don't fall back to guest — keep the FAILED status set
                    // above and abort. Throwing here makes the outer
                    // initialize() catch update the VP status to FAILED with
                    // the underlying reason already on it.
                    throw err;
                }
                // Any other unexpected error during sign-in (e.g.
                // 'Execution context was destroyed' from a navigation racing
                // a page.evaluate) used to fall back to guest, which joins
                // far less reliably. The user explicitly opted into
                // stored-credential login, so guest-fallback violates their
                // intent. Mark FAILED and abort instead.
                log.error('[zoom] Sign-in attempt threw unexpectedly — failing rather than joining as guest:', err);
                if (details.invite.virtualParticipantId) {
                    const { createStatusManager } = await import('./status-manager.js');
                    const statusManager = createStatusManager(details.invite.virtualParticipantId);
                    await statusManager.setFailed(
                        `Zoom sign-in failed unexpectedly: ${err?.message || String(err)}. ` +
                            'Try again, or untick "Use my stored Zoom account" to join as a guest.',
                    );
                }
                throw new Error(`Zoom sign-in error: ${err?.message || String(err)}`);
            }
        }

        // Phase: JOINING. Sign-in (the CPU-heavy phase) is done. NOW bring up
        // the Simli avatar — its background render + ~20fps JPEG encode load
        // (~1800/2048 CPU units) is acceptable here and the avatar must be
        // ready before the prejoin camera toggle below captures the camera.
        log.info('[phase] JOINING — navigating to the meeting and joining');
        await substep('Entering the meeting room…');
        await prepareAvatar();

        log.info('Getting Zoom meeting link.');
        // A password that is the pwd value of a Zoom join link rather than a
        // passcode goes on the join URL, as the link carries it, and is never
        // typed: the passcode box takes only the passcode itself.
        const passwordIsLinkToken =
            !!details.invite.meetingPassword && zoomPasswordKind(details.invite.meetingPassword) === 'link-token';
        if (passwordIsLinkToken) {
            log.info('[zoom] Meeting password is a Zoom link pwd value — passing it on the join URL instead of typing it.');
        }
        // 60s + tolerate a late-but-successful arrival. A bare goto inherits
        // waitUntil:'load' and the 20s page default, and a live join failed
        // that way AFTER the page had already reached the meeting URL (#547).
        await gotoMeetingPage(
            page,
            zoomWebJoinUrl(details.invite.meetingId, details.invite.meetingPassword, details.invite.zoomWebOrigin),
            MEETING_HOST_PATTERNS.zoom,
            'zoom-join',
        );

        // After arriving at the meeting URL, Zoom may redirect to a
        // post-login binding/upsell page (passkey, phone, SMS, "stay
        // signed in?"). Dismiss any "Skip for now" link so the user
        // doesn't have to do it manually. No-op when there's nothing
        // to dismiss; loop handles chained interstitials.
        if (signedInToZoom) {
            try {
                await dismissPostLoginInterstitials(page);
            } catch (err) {
                log.warn('[zoom] post-meeting-URL interstitial dismissal threw (non-fatal):', err);
            }
        }

        // Check for enterprise Zoom authentication requirement
        let enterpriseLogin = false;
        try {
            const authPrompt = await page.waitForSelector('#prompt', { timeout: 5000 });
            if (authPrompt) {
                const promptText = await page.evaluate(() => {
                    const promptDiv = document.querySelector('#prompt');
                    return promptDiv ? promptDiv.textContent : '';
                });
                
                if (promptText && promptText.includes('Sign in to join this meeting')) {
                    log.error('ERROR: Enterprise Zoom authentication required!');
                    log.error('The host requires authentication on the commercial Zoom platform.');
                    log.error('This meeting requires signing in with a commercial Zoom account.');
                    enterpriseLogin = true;

                    // Notify frontend that manual action is required.
                    const { createStatusManager } = await import('./status-manager.js');
                    const sm = details.invite.virtualParticipantId
                        ? createStatusManager(details.invite.virtualParticipantId)
                        : null;
                    if (sm) {
                        await sm.setManualActionRequired(
                            'LOGIN',
                            'Enterprise Zoom authentication required. Please sign in using the VNC viewer.',
                            120,
                        );
                    }

                    // Wait up to 2 min for the human to complete enterprise
                    // login (avatar tile appears). ALWAYS clear the manual
                    // action afterwards — on success AND on timeout — so the
                    // UI never stays stuck on the "auth required" banner. On
                    // timeout, fail cleanly as never-joined instead of
                    // silently continuing into a prejoin flow that can't work.
                    let enterpriseLoggedIn = false;
                    const enterpriseDeadline = Date.now() + 120000;
                    while (Date.now() < enterpriseDeadline) {
                        if (page.isClosed()) break;
                        if (await this.isInMeeting(page)) {
                            enterpriseLoggedIn = true;
                            break;
                        }
                        await new Promise((resolve) => setTimeout(resolve, 1500));
                    }
                    if (enterpriseLoggedIn) {
                        await new Promise((resolve) => setTimeout(resolve, 5000));
                    } else {
                        log.warn('[zoom] Enterprise login not completed within 2 min.');
                    }
                    if (sm) {
                        await sm.clearManualAction().catch(() => {});
                    }
                    if (!enterpriseLoggedIn) {
                        return {
                            reason: 'never-joined',
                            trigger: 'enterprise-login-timeout',
                        };
                    }
                }
            }
        } catch (error) {
            // If selector times out, continue normally (no auth required)
        }

        // if they logged in with enterprise they won't need to put in name password etc so skip
        if (enterpriseLogin === false) {
            // Wait for the prejoin form to settle. Critical after a manual
            // sign-in (reCAPTCHA/2FA solved in VNC): Zoom redirects through
            // app.zoom.us/signin → /wc/<id>/join and re-renders the form, so
            // filling it too early loses the input. See waitForPrejoinReady.
            await substep('Loading the meeting join screen…');
            if (!(await this.waitForPrejoinReady(page))) await this.throwIfMeetingDoesNotExist(page);

            // A non-empty meetingPassword doesn't guarantee Zoom renders
            // #input-for-pwd — Personal Meeting Rooms and passcode-disabled
            // meetings skip it. Probe (primary-only; the selector is
            // stable) and proceed if absent rather than failing the join.
            // Type, verify the value landed, and re-type once if not (the
            // form can still re-mount under us right after settling).
            // A link token was already given on the join URL. If Zoom still
            // asks for a passcode, it did not accept the token (a truncated
            // copy, for one), and typing it would be refused as well, so the
            // user is asked to enter the passcode in the live view instead.
            let passcodeLeftToUser = false;
            if (details.invite.meetingPassword) {
                const findPwd = async (): Promise<ElementHandle<Element> | null> => {
                    for (let attempt = 1; attempt <= 6; attempt++) {
                        const h = await page.$('#input-for-pwd');
                        if (h) {
                            const box = await h.boundingBox().catch(() => null);
                            if (box && box.width > 0 && box.height > 0) return h;
                        }
                        await new Promise((r) => setTimeout(r, 500));
                    }
                    return null;
                };
                let passwordHandle = await findPwd();
                if (passwordHandle && passwordIsLinkToken) {
                    log.warn('[zoom] Zoom still asks for a passcode after the link pwd value was given on the URL.');
                    passcodeLeftToUser = true;
                    if (details.invite.virtualParticipantId) {
                        const { createStatusManager } = await import('./status-manager.js');
                        await createStatusManager(details.invite.virtualParticipantId)
                            .setManualActionRequired(
                                'PASSCODE',
                                'The meeting password looks like the pwd value from a Zoom link and Zoom did not ' +
                                    'accept it; enter the meeting passcode from the invitation and select Join.',
                                PASSCODE_PROMPT_TIMEOUT_SECONDS,
                            )
                            .catch((err) => log.warn('[zoom] Could not raise the passcode prompt (non-fatal):', err));
                    }
                } else if (passwordHandle) {
                    const pwd = details.invite.meetingPassword;
                    let entered = false;
                    for (let attempt = 1; attempt <= 2 && !entered; attempt++) {
                        log.info(`Typing meeting password (attempt ${attempt}).`);
                        await passwordHandle.evaluate((el: Element) => {
                            const i = el as HTMLInputElement;
                            i.focus();
                            i.value = '';
                        }).catch(() => {});
                        await humanType(page, passwordHandle, pwd);
                        const got = await passwordHandle
                            .evaluate((el: Element) => (el as HTMLInputElement).value || '')
                            .catch(() => '');
                        if (got.length === pwd.length) {
                            entered = true;
                        } else {
                            log.warn(
                                `Passcode value mismatch (expected ${pwd.length} chars, got ${got.length}) — re-locating and retrying.`,
                            );
                            const fresh = await findPwd();
                            if (!fresh) break;
                            passwordHandle = fresh;
                        }
                    }
                    if (!entered) {
                        log.warn('Could not reliably enter meeting passcode after retries — continuing; Join may reject it.');
                    }
                } else if (passwordIsLinkToken) {
                    log.info('[zoom] Zoom accepted the link pwd value — no passcode box shown.');
                } else {
                    log.info('Meeting does not require a password — skipping password entry.');
                }
            }

            await substep('Setting up audio and video…');
            log.info('Checking audio button state with retry...');
            // Wait for audio button to appear (handles loading state)
            const audioResult = await this.waitForButtonWithRetry(
                page,
                ['svg.SvgAudioMute', 'svg.SvgAudioUnmute'],
                'zoom.join.audioToggle',
                'Zoom join-screen microphone toggle button (mute/unmute icon)',
            );
            
            if (audioResult && !voiceAssistant.isEnabled()) {
                if (audioResult.selector === 'svg.SvgAudioMute') {
                    log.info('Audio is unmuted, clicking to mute it.');
                    await clickClickableAncestor(audioResult.element);
                } else {
                    log.info('Audio is already muted, skipping click.');
                }
            } else if (voiceAssistant.isEnabled()) {
                log.info('Voice assistant enabled - keeping microphone unmuted for agent audio');
                if (audioResult && audioResult.selector === 'svg.SvgAudioUnmute') {
                    log.info('Audio is muted, clicking to unmute it for voice assistant.');
                    await clickClickableAncestor(audioResult.element);
                }
            } else {
                log.warn('Warning: Could not find audio button in either state after retries.');
            }

            log.info('Checking video button state with retry...');
            // Wait for video button to appear (handles loading state)
            const videoResult = await this.waitForButtonWithRetry(
                page,
                ['svg.SvgVideoOn', 'svg.SvgVideoOff'],
                'zoom.join.videoToggle',
                'Zoom join-screen camera toggle button (video on/off icon)',
            );
            
            if (videoResult && simliAvatar.isConnected()) {
                // Simli avatar active - ensure video is ON, then force Zoom to
                // (re-)acquire the camera so our getUserMedia override actually
                // fires. The avatar reaches Zoom only when Zoom calls
                // getUserMedia({video}); if the prejoin already shows video as
                // "on", Zoom may never call it and the camera stays blank. A
                // deliberate off→on toggle guarantees a fresh getUserMedia.
                if (videoResult.selector === 'svg.SvgVideoOff') {
                    // Currently off → single click turns it on (fresh getUserMedia).
                    log.info('Simli avatar active - clicking to turn video ON for avatar camera.');
                    await clickClickableAncestor(videoResult.element);
                } else {
                    // Currently on → toggle off then on to force a fresh
                    // getUserMedia call that the override can intercept.
                    log.info('Simli avatar active - video already on; toggling off→on to force camera (re)acquire.');
                    await clickClickableAncestor(videoResult.element);
                    await new Promise((r) => setTimeout(r, 800));
                    const reVideo = await this.waitForButtonWithRetry(
                        page,
                        ['svg.SvgVideoOn', 'svg.SvgVideoOff'],
                        'zoom.join.videoToggle',
                        'Zoom join-screen camera toggle button (video on/off icon)',
                        6,
                        500,
                    );
                    if (reVideo && reVideo.selector === 'svg.SvgVideoOff') {
                        await clickClickableAncestor(reVideo.element);
                    } else if (reVideo) {
                        // Already back on somehow — leave it on.
                        log.info('Simli avatar active - video already back on after toggle.');
                    }
                }
                // Eagerly connect the relay consumer + canvas in the meeting
                // frames so the avatar feed is populated the moment Zoom pulls.
                await simliAvatar.connectStreamToMeetingPage(page).catch(() => null);
            } else if (videoResult) {
                if (videoResult.selector === 'svg.SvgVideoOn') {
                    log.info('Video is on, clicking to turn it off.');
                    await clickClickableAncestor(videoResult.element);
                } else {
                    log.info('Video is already off, skipping click.');
                }
            } else {
                log.warn('Warning: Could not find video button in either state after retries.');
            }

            // Always overwrite the prejoin display name with the scribe
            // identity (a signed-in account otherwise pre-fills its own
            // name). Clear before typing — typing alone appends, yielding
            // e.g. "Bob Strahan-LMALMA (user@…)".
            const nameResult = await findElementWithFallback(
                page,
                ['#input-for-name'],
                {
                    intent: 'Zoom join-screen display-name input field',
                    platform: 'ZOOM',
                    step: 'zoom.join.name',
                },
                { maxRetries: 6, delayMs: 500 },
            );
            if (nameResult) {
                await nameResult.element.evaluate((el: Element) => {
                    const i = el as HTMLInputElement;
                    i.focus();
                    i.value = '';
                });
                log.info(`Setting display name to scribe identity ("${details.scribeIdentity}").`);
                await humanType(page, nameResult.element, details.scribeIdentity);
                const got = await nameResult.element.evaluate(
                    (el: Element) => (el as HTMLInputElement).value || '',
                );
                if (got !== details.scribeIdentity) {
                    log.warn(
                        `Display-name value mismatch (expected "${details.scribeIdentity}", got "${got}") — clearing and re-typing.`,
                    );
                    await nameResult.element.evaluate((el: Element) => {
                        const i = el as HTMLInputElement;
                        i.focus();
                        i.value = '';
                    });
                    await humanType(page, nameResult.element, details.scribeIdentity);
                }
            } else if (!signedInToZoom) {
                log.warn('LMA Virtual Participant was unable to join the meeting.');
                throw new Error('Meeting not found or invalid meeting ID');
            } else {
                log.info('No prejoin name field on this page — skipping.');
            }

            // Submit the prejoin form, then VERIFY we actually left it. A
            // single click often silently no-ops when the passcode didn't
            // register (e.g. it was typed into a form that re-mounted), and
            // the VP then sits on the prejoin screen until waitingTimeout. So
            // we click, check whether we advanced, and if not re-enter the
            // passcode and re-click once before giving up to the admission
            // poll (which the dialog-watchdog also covers).
            const clickJoin = async (): Promise<void> => {
                const joinButtonResult = await findElementWithFallback(
                    page,
                    [
                        'button.zm-btn.preview-join-button',
                        'button.preview-join-button',
                        'button[type="submit"].zm-btn',
                    ],
                    {
                        intent: 'Zoom prejoin "Join" button that submits the meeting prejoin form',
                        platform: 'ZOOM',
                        step: 'zoom.join.submit',
                    },
                    { maxRetries: 10, delayMs: 500 },
                );
                if (joinButtonResult) {
                    log.info('Clicking Join button to enter the meeting.');
                    await humanClick(page, joinButtonResult.element);
                } else if (nameResult) {
                    log.warn('Could not locate Join button — pressing Enter on name field as fallback.');
                    await nameResult.element.press('Enter').catch(() => {});
                } else {
                    log.warn('Could not locate Join button or name field — pressing Enter on page.');
                    await page.keyboard.press('Enter').catch(() => {});
                }
            };

            // Did the click advance us past the prejoin form? Poll briefly.
            const waitLeftPrejoin = async (ms: number): Promise<boolean> => {
                const until = Date.now() + ms;
                while (Date.now() < until) {
                    if (page.isClosed()) return false;
                    if (await this.hasLeftPrejoin(page)) return true;
                    await new Promise((r) => setTimeout(r, 500));
                }
                return false;
            };

            if (passcodeLeftToUser) {
                // The user enters the passcode and selects Join in the live
                // view. Clicking Join here with an empty passcode box would
                // only show Zoom's error under their cursor.
                await substep('Waiting for the meeting passcode to be entered in the live view…');
                const left = await waitLeftPrejoin(PASSCODE_PROMPT_TIMEOUT_SECONDS * 1000);
                if (details.invite.virtualParticipantId) {
                    const { createStatusManager } = await import('./status-manager.js');
                    await createStatusManager(details.invite.virtualParticipantId)
                        .clearManualAction()
                        .catch(() => {});
                }
                if (!left) {
                    log.warn('[zoom] The meeting passcode was not entered in the live view in time.');
                    return { reason: 'never-joined', trigger: 'pre-join:passcode-not-entered' };
                }
                log.info('[zoom] Left the prejoin screen after the passcode was entered in the live view.');
            } else {
                await clickJoin();
            }

            if (!passcodeLeftToUser && !(await waitLeftPrejoin(6000))) {
                log.warn('Join did not advance the prejoin screen — re-entering passcode and retrying once.');
                await substep('Re-attempting to join the meeting…');
                // Re-enter passcode if the field is still there (it being
                // present is itself the signal Join didn't take). A link
                // token is never typed: it is on the join URL already.
                if (details.invite.meetingPassword && !passwordIsLinkToken) {
                    const pwd2 = await page.$('#input-for-pwd');
                    if (pwd2) {
                        await pwd2.evaluate((el: Element) => {
                            const i = el as HTMLInputElement;
                            i.focus();
                            i.value = '';
                        }).catch(() => {});
                        await humanType(page, pwd2, details.invite.meetingPassword);
                    }
                }
                await clickJoin();
                if (await waitLeftPrejoin(6000)) {
                    log.info('Join succeeded on retry — left the prejoin screen.');
                } else if (this.isOffMeetingPage(page)) {
                    // Zoom bounced us to a sign-in wall / CAPTCHA. Fail loudly:
                    // reporting ACTIVE here means transcribing silence for the
                    // whole meeting while the UI claims everything is fine.
                    throw new Error(
                        `Zoom redirected the Virtual Participant away from the meeting to ${page.url()} ` +
                            '— sign-in or CAPTCHA challenge, so the meeting was never joined.',
                    );
                } else {
                    log.warn('Still on prejoin after retry — handing off to admission poll / dialog-watchdog.');
                }
            } else if (!passcodeLeftToUser) {
                log.info('Left the prejoin screen — proceeding to admission wait.');
            }
        }

        // Start the AI-driven unknown-dialog watchdog BEFORE we begin the
        // waiting-room poll. Previously we only started this watchdog after
        // the meeting was joined (line ~679 below), which meant Zoom's
        // bot-detection dialog ("We detected you may be a bot") on the
        // prejoin page would sit unrecognized for the full waitingTimeout
        // (5 min) and the VP would exit silently. The watchdog asks Claude
        // (vision + DOM) to classify any visible modal — CONSENT auto-
        // clicks, CAPTCHA/BLOCKED/LOGIN_REQUIRED escalates to
        // MANUAL_ACTION_REQUIRED so the user can clear it via VNC.
        if (isResolverEnabled()) {
            this.startUnknownDialogWatchdog(page);
        }

        log.info('Waiting.');
        await substep('Waiting to be admitted to the meeting…');
        // Poll for the avatar selector instead of a single waitForSelector
        // call so we can dynamically extend the timeout when the watchdog
        // has escalated to MANUAL_ACTION_REQUIRED. Otherwise the 5-min
        // waitingTimeout fires while the human is still trying to clear
        // the verification / sign-in challenge in VNC, and the
        // VP exits before they finish.
        const POLL_INTERVAL_MS = 1500;
        const startWait = Date.now();
        const baseDeadline = startWait + details.waitingTimeout;
        // When MANUAL_ACTION is active, give the user up to 5 extra
        // minutes from the moment they cleared the original deadline.
        const MANUAL_ACTION_GRACE_MS = 5 * 60 * 1000;
        let admitted = false;
        let lastProgressBump = Date.now();
        // AI second-opinion cadence. The CSS heuristic (isInMeeting) is fast and
        // runs every poll; Claude's join-state classifier is expensive, so we
        // only consult it periodically while the heuristic keeps saying "not in
        // yet". This is the safety net for the failure mode where Zoom renamed
        // its in-meeting classes and the heuristic never fired even though we
        // were admitted (VP sat at "Waiting." forever). It also lets us end the
        // wait early on an error/removed/blocked screen instead of timing out.
        let lastAiCheck = Date.now();
        const AI_CHECK_INTERVAL_MS = 30_000;
        const sm = details.invite.virtualParticipantId
            ? (await import('./status-manager.js')).createStatusManager(
                  details.invite.virtualParticipantId,
              )
            : null;
        while (true) {
            if (page.isClosed()) break;
            try {
                if (await this.isInMeeting(page)) {
                    admitted = true;
                    break;
                }
            } catch {
                /* ignore — page may be navigating */
            }
            await this.throwIfMeetingDoesNotExist(page);
            // Heuristic still says "not in". Ask Claude what screen we're really
            // on every AI_CHECK_INTERVAL_MS so a class-rename can't strand us.
            if (isResolverEnabled() && Date.now() - lastAiCheck > AI_CHECK_INTERVAL_MS) {
                lastAiCheck = Date.now();
                try {
                    const verdict = await classifyJoinState(page, { platform: 'ZOOM' });
                    if (verdict) {
                        log.info(`[zoom] AI join-state check: ${verdict.state} — ${verdict.reason}`);
                        if (verdict.state === 'in-meeting') {
                            log.info('[zoom] AI confirms we are in the meeting (CSS heuristic missed it) — proceeding.');
                            admitted = true;
                            break;
                        }
                        if (verdict.state === 'error') {
                            log.warn(`[zoom] AI detected an error/blocked screen during admission wait: ${verdict.reason}`);
                            return { reason: 'never-joined', trigger: 'pre-join:ai-error-screen' };
                        }
                    }
                } catch (e) {
                    log.warn('[zoom] AI join-state check failed (non-fatal):', e);
                }
            }
            // Keep the UI alive during the (potentially minutes-long) wait so
            // it never looks frozen — refresh the JOINING detail + updatedAt
            // every ~20s with elapsed seconds. Skip if MANUAL_ACTION is
            // active (that has its own banner we don't want to overwrite).
            if (Date.now() - lastProgressBump > 20000) {
                lastProgressBump = Date.now();
                const secs = Math.round((Date.now() - startWait) / 1000);
                const current = sm ? await sm.getCurrentStatus().catch(() => null) : null;
                if (current !== 'MANUAL_ACTION_REQUIRED') {
                    await substep(`Waiting to be admitted to the meeting… (${secs}s — host may need to admit the participant)`);
                }
            }
            // Check current status — if MANUAL_ACTION_REQUIRED, extend deadline.
            let extended = false;
            if (sm && Date.now() > baseDeadline) {
                try {
                    const current = await sm.getCurrentStatus();
                    if (current === 'MANUAL_ACTION_REQUIRED') {
                        // Grant extra grace; re-evaluate every poll until
                        // the watchdog clears the manual action OR the user
                        // hits the manualActionTimeoutSeconds (handled by
                        // the watchdog itself when the dialog disappears).
                        if (Date.now() < baseDeadline + MANUAL_ACTION_GRACE_MS) {
                            extended = true;
                        }
                    }
                } catch {
                    /* couldn't read status; fall through */
                }
            }
            if (Date.now() > baseDeadline && !extended) {
                log.info('LMA Virtual Participant was not admitted into the meeting.');
                return { reason: 'never-joined', trigger: 'pre-join:not-admitted' };
            }
            await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
        }
        if (!admitted) {
            log.info('LMA Virtual Participant was not admitted into the meeting.');
            return { reason: 'never-joined', trigger: 'pre-join:not-admitted' };
        }
        // Admitted: from here the dialog watchdog treats unclassified dialogs as in-meeting (meeting-phase.ts).
        noteMeetingJoined();

        // Dismiss any Zoom popups (recording consent, language interpretation, etc.)
        // Wrapped in safeEvaluate: this install observed hanging post-join
        // (CDP evaluate never resolving), which froze the whole join sequence
        // — the VP was in the room but never opened chat / posted intro / went
        // ACTIVE. A timeout lets the sequence proceed even if the install
        // stalls (the popup auto-dismiss is best-effort anyway).
        log.info('Setting up Zoom popup auto-dismiss handler.');
        await safeEvaluate(page, 'popup-dismiss-install', () => {
            // Text patterns that indicate a dismissible consent/info popup.
            // Only modals whose text matches one of these will be auto-dismissed.
            const POPUP_TEXT_PATTERNS = [
                'recording',
                'consent',
                'recorded',
                'language interpretation',
                'translation',
                'request language',
                'by joining',
                'acknowledg',
            ];

            // Modal container selectors - only look inside actual overlay modals,
            // never match toolbar buttons or the main meeting UI.
            const MODAL_SELECTORS = [
                '.zm-modal',
                '.zm-modal-legacy',
                '[role="alertdialog"]',
                '.ReactModal__Content',
                '.recording-disclaimer-dialog',
            ];

            const checkAndDismissPopups = (): boolean => {
                let dismissed = false;

                for (const modalSel of MODAL_SELECTORS) {
                    const modals = document.querySelectorAll(modalSel);
                    modals.forEach((modal) => {
                        const modalEl = modal as HTMLElement;
                        // Skip invisible/hidden modals
                        if (!modalEl || modalEl.offsetParent === null) return;

                        const modalText = modalEl.textContent?.toLowerCase() || '';
                        const isRelevantPopup = POPUP_TEXT_PATTERNS.some(
                            pattern => modalText.includes(pattern)
                        );
                        if (!isRelevantPopup) return;

                        // Try to find and click the primary action button within this modal
                        const actionButtonSelectors = [
                            '.zm-modal-footer-default-actions button.zm-btn--primary',
                            'button.zm-btn--primary',
                            'button.zm-btn-legacy.zm-btn--primary',
                            'button.zm-btn__outline--blue',
                        ];

                        for (const btnSel of actionButtonSelectors) {
                            const btn = modalEl.querySelector(btnSel) as HTMLElement;
                            if (btn && btn.offsetParent !== null) {
                                console.log(`[LMA] Auto-dismissing popup: "${modalText.substring(0, 80).trim()}...", clicking: "${btn.textContent?.trim()}"`);
                                btn.click();
                                dismissed = true;
                                return;
                            }
                        }

                        // Fallback: find any button with dismiss-like text
                        const allButtons = modalEl.querySelectorAll('button');
                        for (const btn of allButtons) {
                            const btnText = btn.textContent?.trim().toLowerCase() || '';
                            if (['got it', 'i agree', 'ok', 'okay', 'continue', 'accept', 'consent', 'agree', 'close', 'dismiss'].includes(btnText)) {
                                console.log(`[LMA] Auto-dismissing popup by button text: "${btn.textContent?.trim()}"`);
                                (btn as HTMLElement).click();
                                dismissed = true;
                                return;
                            }
                        }
                    });
                }

                return dismissed;
            };

            // Check immediately in case popup is already present
            checkAndDismissPopups();

            // Set up MutationObserver to catch popups that appear after join
            const observer = new MutationObserver(() => {
                checkAndDismissPopups();
            });

            observer.observe(document.body, {
                childList: true,
                subtree: true,
            });

            // Also poll periodically as a safety net (some popups may not trigger mutations reliably)
            let pollCount = 0;
            const maxPolls = 60; // Poll for up to 30 seconds (500ms interval)
            const pollInterval = setInterval(() => {
                checkAndDismissPopups();
                pollCount++;
                if (pollCount >= maxPolls) {
                    clearInterval(pollInterval);
                    // Keep the MutationObserver running for popups that may appear later
                }
            }, 500);

            // Store cleanup function for later if needed
            (window as any).__lmaPopupDismissCleanup = () => {
                observer.disconnect();
                clearInterval(pollInterval);
            };
        });

        // Brief settle for an immediately-present popup. The auto-dismiss
        // handler above is a self-running MutationObserver + poller, so we
        // don't need to block long here — keep this short so the intro
        // message posts ASAP after admission rather than a couple seconds
        // later. (The dominant historical delay was CPU contention from the
        // avatar during join, now removed by deferring Simli init.)
        await new Promise(resolve => setTimeout(resolve, 500));
        log.info('Popup handler active, proceeding to open chat.');

        // Zoom's feature callouts and advisory banners ("Introducing My Notes",
        // the hardware-acceleration banner) are not modals, so the handler
        // above leaves them; dismiss them for the whole meeting.
        this.startOverlayDismisser(page);

        // (Note: the unknown-dialog watchdog is already running — started
        // before the waiting-room poll above so it can catch verification /
        // blocking dialogs that appear on the prejoin page. It keeps running for
        // the rest of the meeting to catch consent/recording-notice/etc.
        // dialogs that may appear after the join.)

        // Opening chat + posting the intro is best-effort: the VP has already
        // joined the meeting and is capturing audio, so a chat hiccup (e.g. a
        // transient Zoom window pushing the chat button off-viewport) must
        // NEVER fail the meeting. Swallow any error and keep going.
        await substep('In the meeting — posting introduction…');
        try {
            await this.openChatPanel(page);
            log.info('Sending introduction messages.');
            await this.sendMessages(page, details.introMessages);
        } catch (err) {
            log.warn('[zoom] Opening chat / posting intro failed (non-fatal, staying in meeting):', err);
        }

        // The prejoin "video on" toggle often doesn't survive admission — verify
        // the in-meeting camera is actually on and (re)start it if not. Avatar
        // only; best-effort.
        try {
            await this.ensureInMeetingVideoOn(page);
        } catch (err) {
            log.warn('[zoom] Post-join video check failed (non-fatal):', err);
        }
        // Then keep watching: Zoom's "Something went wrong" can flip the camera
        // off mid-meeting (the avatar disappears though Simli/bridge stay
        // healthy). This re-clicks Start Video whenever that happens — the
        // automated version of the manual VNC re-enable.
        this.startCameraWatchdog(page);

        // Set up attendee change monitoring
        // Leaves only once the count has stayed at one or fewer for
        // ALONE_HOLD_MS, not on the first such reading (alone-debounce.ts),
        // and, until somebody else has been counted, not before the
        // first-attendee wait is over (first-attendee-wait.ts).
        const firstAttendee = new FirstAttendeeWait();
        const aloneDebounce = new AloneDebounce(() => {
            log.info(`LMA Virtual Participant got lonely and left (one attendee or fewer for ${ALONE_HOLD_MS / 1000} s).`);
            details.start = false;
            this.requestEnd({ reason: 'alone-in-meeting', trigger: 'attendees-left' });
        }, ALONE_HOLD_MS, firstAttendee);
        page.once('close', () => aloneDebounce.cancel());
        await page.exposeFunction('attendeeChange', async (number: number) => {
            meetingConsent.noteAttendeeCount(number);
            if (number <= 1 && !aloneDebounce.pending) log.info(`[attendees] count ${number}: leaving in ${Math.round(Math.max(ALONE_HOLD_MS, firstAttendee.remainingMs()) / 1000)} s unless somebody is still here`);
            aloneDebounce.note(number);
        });

        // Resolve attendee-counter selector node-side first so we can fall back to AI if Zoom changes the class.
        let attendeeCounterSelector: string | null = '.footer-button__number-counter';
        if (!(await page.$(attendeeCounterSelector))) {
            const found = await findElementWithFallback(
                page,
                [],
                {
                    intent: 'Zoom toolbar element showing the current attendee count number',
                    platform: 'ZOOM',
                    step: 'zoom.monitor.attendeeCounter',
                },
                { maxRetries: 1, delayMs: 100 },
            );
            attendeeCounterSelector = found ? found.selector : null;
        }
        if (attendeeCounterSelector) {
            log.info(`Listening for attendee changes via selector: ${attendeeCounterSelector}`);
            await page.evaluate((selector: string) => {
                const targetNode = document.querySelector(selector);
                const config = { characterData: true, subtree: true };
                const callback = (mutationList: MutationRecord[]) => {
                    const number = parseInt(
                        mutationList[mutationList.length - 1].target.textContent || '0'
                    );
                    (window as any).attendeeChange(number);
                    if ((window as any).attendeeCountReport) {
                        (window as any).attendeeCountReport(number);
                    }
                };
                const observer = new MutationObserver(callback);
                if (targetNode) {
                    observer.observe(targetNode, config);
                    // Report initial value so the speaker-watchdog has a baseline.
                    const initial = parseInt(targetNode.textContent || '1');
                    if ((window as any).attendeeCountReport) {
                        (window as any).attendeeCountReport(initial);
                    }
                }
            }, attendeeCounterSelector);
        } else {
            log.info('No attendee counter selector available — skipping attendee monitoring');
        }

        // Participants-panel watchdog: the MutationObserver above only fires
        // when the count *number* changes. If Zoom kicks the VP out (host
        // removes, "your account signed in elsewhere", network drop showing
        // an error screen), the counter element disappears entirely and no
        // mutation event fires. Poll the panel every ZOOM_COUNTER_POLL_MS as a
        // backup; this is also a more reliable "lonely VP" signal than the
        // observer-based one, which sometimes misses the transition. The rules
        // are decideZoomCounterAction (end-signals.ts):
        //   - counter present, count <= 1 for ZOOM_COUNTER_POLLS_BEFORE_ALONE
        //     polls: the VP is alone, end.
        //   - counter gone (or the page unreadable) while a participant has
        //     been active within the liveness window (meeting-liveness.ts):
        //     the meeting is live and the toolbar is hidden or re-rendering,
        //     so the reading is not counted (#1148).
        //   - counter gone for ZOOM_COUNTER_POLLS_BEFORE_REMOVED polls with no
        //     participant activity: the VP is no longer in the meeting, end.
        // Zoom's own end and removal dialogs (below) are the prompt signal for
        // a removal; this is the backstop for one that shows no dialog.
        if (attendeeCounterSelector) {
            const counterSelector = attendeeCounterSelector;
            const counterState: ZoomCounterState = { consecutiveMissing: 0, consecutiveLonely: 0 };
            let vetoReported = false;
            let firstAttendeeWaitReported = false;
            const watchdogTimer = setInterval(async () => {
                if (page.isClosed()) {
                    clearInterval(watchdogTimer);
                    return;
                }
                let result: ZoomCounterReading;
                try {
                    result = await page.evaluate((sel: string): ZoomCounterReading => {
                        const counter = document.querySelector(sel);
                        if (!counter) return { state: 'COUNTER_GONE' };
                        const n = parseInt(counter.textContent || '0', 10);
                        return { state: 'OK', count: Number.isFinite(n) ? n : 0 };
                    }, counterSelector);
                } catch {
                    // page.evaluate threw — page closed, navigated away, or CDP error.
                    result = { state: 'PAGE_DEAD' };
                }
                if (result.state === 'OK') {
                    meetingConsent.noteAttendeeCount(result.count);
                    firstAttendee.note(result.count);
                    vetoReported = false;
                }
                const action = decideZoomCounterAction(result, counterState, participantsActiveWithin());
                if (action === 'end-alone' && !firstAttendee.mayLeaveAlone()) {
                    if (!firstAttendeeWaitReported) {
                        firstAttendeeWaitReported = true;
                        log.info(
                            `[participants-watchdog] only ${result.state === 'OK' ? result.count : '?'} attendee(s) and nobody else has joined yet — waiting up to ${Math.round(firstAttendee.remainingMs() / 1000)} s more for the first attendee`,
                        );
                    }
                    return;
                }
                if (action === 'vetoed' && !vetoReported) {
                    vetoReported = true;
                    log.info(
                        `[participants-watchdog] counter absent (state=${result.state}) but participants were active recently; the meeting is live, not leaving`,
                    );
                } else if (action === 'end-removed') {
                    log.info(
                        `[participants-watchdog] counter absent for ${counterState.consecutiveMissing} polls (state=${result.state}) with no participant activity — VP appears to have been removed from the meeting`,
                    );
                    clearInterval(watchdogTimer);
                    details.start = false;
                    this.requestEnd({
                        reason: 'removed-from-meeting',
                        // The state goes after a colon so that
                        // normalizeExitTrigger slugs it, as it does every
                        // other detail a trigger carries.
                        trigger: `participants-ui:${result.state.toLowerCase()}`,
                    });
                } else if (action === 'end-alone' && result.state === 'OK') {
                    log.info(
                        `[participants-watchdog] only ${result.count} attendee(s) for ${counterState.consecutiveLonely} polls — leaving meeting`,
                    );
                    clearInterval(watchdogTimer);
                    details.start = false;
                    this.requestEnd({
                        reason: 'alone-in-meeting',
                        trigger: 'participants-watchdog',
                    });
                }
            }, ZOOM_COUNTER_POLL_MS);
        }

        // Set up speaker change monitoring
        let lastSpeakerEventAt = Date.now();
        let lastReportedAttendeeCount = 1;
        await page.exposeFunction('speakerChange', async (speaker: string) => {
            lastSpeakerEventAt = Date.now();
            await transcriptionService.speakerChange(speaker);
        });
        // Watch attendee count separately so the safety net can wait until
        // there's actually >1 person before flagging a stuck observer.
        await page.exposeFunction('attendeeCountReport', async (count: number) => {
            lastReportedAttendeeCount = count;
        });

        log.info('Listening for speaker changes.');
        await page.evaluate((vpIdentity: string) => {
            let observer: MutationObserver | null = null;
            let lastSpeaker: string | null = null;
            let micActivityTimeout: any = null;
            let isVPSpeaking = false;
            const MIC_ACTIVITY_THRESHOLD = 5; // px
            const MIC_SILENCE_DELAY = 2000; // ms - increased to 2 seconds to handle pauses in speech

            // Default active-speaker selectors. Kept on window so the node-side
            // liveness watchdog can prepend a fresh one if Zoom renames the DOM.
            const DEFAULT_SPEAKER_SELECTORS = [
                // Normal mode - main view (prioritized: shows active speaker)
                '.single-main-container__video-frame .video-avatar__avatar-footer span',
                // Screen sharing mode - suspension window (small video)
                '.single-suspension-container__video-frame .video-avatar__avatar-footer span',
                // Fallback - any avatar footer
                '.video-avatar__avatar-footer span[role="none"]',
            ];
            (window as any).__lmaSpeakerSelectors = DEFAULT_SPEAKER_SELECTORS.slice();
            (window as any).__lmaSetSpeakerSelectors = (extra: string[]) => {
                const cur = (window as any).__lmaSpeakerSelectors as string[];
                for (const s of extra) {
                    if (s && !cur.includes(s)) cur.unshift(s);
                }
            };

            // Function to get current speaker from any view
            function getCurrentSpeaker(): string | null {
                // Defensive: never let a missing/empty global throw inside the
                // observer callback (that would silently kill all speaker events).
                const selectors: string[] =
                    (window as any).__lmaSpeakerSelectors || DEFAULT_SPEAKER_SELECTORS;

                let vpName: string | null = null;
                for (const selector of selectors) {
                    const element = document.querySelector(selector);
                    const name = element?.textContent?.trim();
                    if (name) {
                        // Skip the VP's own name - we want the OTHER participant
                        if (name === vpIdentity) {
                            vpName = name;
                            continue;
                        }
                        return name;
                    }
                }
                // If only the VP name was found (VP is the only/active speaker), return it
                return vpName;
            }

            function notifySpeakerChange(speaker: string) {
                if (speaker && speaker !== lastSpeaker) {
                    console.log('Speaker changed from', lastSpeaker, 'to', speaker);
                    lastSpeaker = speaker;
                    (window as any).speakerChange(speaker);
                }
            }

            function setupObserver() {
                // Disconnect existing observer if any
                if (observer) {
                    observer.disconnect();
                    observer = null;
                }

                // Find a stable parent element that's always present
                const parentNode = document.querySelector('.meeting-app');
                if (!parentNode) {
                    console.log('Parent container not found');
                    return;
                }

                const config = { 
                    childList: true, 
                    subtree: true,
                    characterData: true,
                    attributes: true,
                    attributeFilter: ['style']
                };

                const callback = (mutationList: MutationRecord[]) => {
                    // Check for microphone activity (VP speaking)
                    const micIndicator = document.querySelector('.audio-level-indicator') as HTMLElement;
                    if (micIndicator) {
                        const height = parseFloat(micIndicator.style.height || '0');
                        
                        if (height > MIC_ACTIVITY_THRESHOLD) {
                            // VP is speaking
                            if (!isVPSpeaking) {
                                isVPSpeaking = true;
                                notifySpeakerChange(vpIdentity);
                            }
                            
                            // Reset silence timer - but don't trigger speaker change yet
                            if (micActivityTimeout) {
                                clearTimeout(micActivityTimeout);
                            }
                            micActivityTimeout = setTimeout(() => {
                                // VP stopped speaking - revert to screen speaker
                                if (isVPSpeaking) {
                                    isVPSpeaking = false;
                                    const screenSpeaker = getCurrentSpeaker();
                                    if (screenSpeaker) {
                                        notifySpeakerChange(screenSpeaker);
                                    }
                                }
                            }, MIC_SILENCE_DELAY);
                        }
                    }
                    
                    // Also check for speaker changes from other participants
                    // Only update if VP is not currently speaking
                    if (!isVPSpeaking) {
                        const speaker = getCurrentSpeaker();
                        if (speaker) {
                            notifySpeakerChange(speaker);
                        }
                    }
                };

                observer = new MutationObserver(callback);
                observer.observe(parentNode, config);

                // Handle initial state
                const initialSpeaker = getCurrentSpeaker();
                if (initialSpeaker) {
                    console.log('Initial speaker:', initialSpeaker);
                    lastSpeaker = initialSpeaker;
                    (window as any).speakerChange(initialSpeaker);
                }
            }

            // Wait for Zoom UI to be ready, then setup observer
            setTimeout(setupObserver, 2000);
        }, details.scribeIdentity);

        // Node-side liveness watchdog: if no speaker change has been seen for
        // 60s while the meeting reports >1 attendee, ask Claude to find the
        // active-speaker name selector and inject it into the in-page list.
        // Cached in DDB so subsequent meetings get the new selector instantly.
        if (isResolverEnabled()) {
            const SPEAKER_STALL_MS = 60_000;
            const watchdog = setInterval(async () => {
                try {
                    if (page.isClosed()) {
                        clearInterval(watchdog);
                        return;
                    }
                    const idleMs = Date.now() - lastSpeakerEventAt;
                    if (idleMs < SPEAKER_STALL_MS) return;
                    if (lastReportedAttendeeCount <= 1) return;
                    log.info(
                        `[speaker-watchdog] no speaker events in ${Math.floor(idleMs / 1000)}s with ${lastReportedAttendeeCount} attendees — asking AI for a fresh selector`,
                    );
                    const found = await findElementWithFallback(
                        page,
                        [],
                        {
                            intent: 'Element on the Zoom meeting screen that shows the name label of the currently active/spotlighted speaker (the participant whose video tile is highlighted as speaking)',
                            platform: 'ZOOM',
                            step: 'zoom.monitor.activeSpeaker',
                        },
                        { maxRetries: 1, delayMs: 100 },
                    );
                    if (found) {
                        await page.evaluate((sel: string) => {
                            const fn = (window as any).__lmaSetSpeakerSelectors;
                            if (fn) fn([sel]);
                        }, found.selector);
                        // Reset the timer so we don't spam the resolver if the new selector also stalls.
                        lastSpeakerEventAt = Date.now();
                    }
                } catch (err) {
                    log.warn('[speaker-watchdog] error:', err);
                }
            }, 30_000);
        }

        // Set up message monitoring with LMA features
        // A row's images and file cards, for the chat capture, while "Capture
        // chat attachments" is on (chat-attachments.ts). An image is fetched
        // in the page; a file card is clicked, and the download Zoom starts is
        // read back (measured with the VP signed in to Zoom). Nothing is
        // fetched until the message has been added to the transcript.
        const attachmentsOf = (row: ZoomChatRaw): IncomingChatAttachment[] | undefined => {
            if (!row.attachments?.length || !captureChatAttachmentsSetting()) return undefined;
            return zoomChatAttachments(row, {
                blob: (src) => pageBlobFetcher(page, src),
                fileCard: (messageId, index) =>
                    downloadFetcher(async () => {
                        const card = page.locator(`[data-id="${messageId}"] ${ZOOM_CHAT_SELECTORS.fileCard}`).nth(index);
                        const [download] = await Promise.all([
                            page.waitForEvent('download', { timeout: 20_000 }),
                            card.click({ timeout: 5_000 }),
                        ]);
                        return download;
                    }),
            });
        };

        const onChatRow = async (
            message: string,
            messageId?: string | null,
            links?: string[],
            attachments?: IncomingChatAttachment[],
        ): Promise<void> => {
            // `message` is the row's aria-label, sender and recipient included.
            // Every command below is matched against the body alone.
            const { sender, recipient, body: rawBody, time } = parseZoomChatLabel(message);
            const audience = zoomChatAudience(recipient);
            // Which LMA VP the message is for, when there are several
            // (chat-addressing.ts). One for another VP, or the bare "LMA" with
            // several here, is meeting chat only. A private message, or one
            // whose recipient the label does not show, is not acted on at all.
            const route = chatAddressing.route(rawBody, sender, audience);
            if (!route.act) {
                meetingChat.offer({
                    platform: 'zoom',
                    text: rawBody,
                    commandText: route.text,
                    sender,
                    id: messageId,
                    platformTime: time,
                    audience,
                    links,
                    attachments,
                });
                return;
            }
            // Read with its address reduced to "LMA".
            const body = route.text;
            // A consent reply, or "LMA start" while consent is withheld.
            if (await meetingConsent.handleChat(sender, body, undefined, { id: messageId ?? null, platformTime: time ?? null })) return;
            // Checked ahead of pause/resume so an assistant-mode toggle lands
            // whether or not transcription is paused; the two vocabularies are
            // disjoint. Parsed from the body rather than the raw row, so the
            // "<sender> to <recipient>" prefix is not part of the match.
            const assistantToggle = parseAssistantChatCommand(body);
            // A question for the meeting assistant; answered in the background
            // so a slow answer does not hold up the next command.
            const chatQuestion = assistantToggle ? null : parseChatQuestion(body);
            // Not a branch of the chain below: a question is still meeting chat,
            // and is recorded as such.
            if (chatQuestion) {
                void startChatAnswer(chatQuestion, sender, 'zoom', async (messages, answered) => {
                    await this.sendMessages(page, messages);
                    // The meeting assistant's answer, not a notice, is added to the
                    // transcript when the question was (meeting-chat.ts).
                    if (answered) {
                        meetingChat.offerAnswer({ platform: 'zoom', text: rawBody, sender, id: messageId }, messages);
                    }
                });
            }
            if (matchesEndCommand(body)) {
                log.info(`LMA Virtual Participant has been asked to leave by ${sender || 'a participant'} (message of ${String(body ?? '').length} characters)`);
                await this.sendMessages(page, exitMessagesFor(sender));
                details.start = false;
                this.requestEnd({
                    reason: 'end-command',
                    trigger: 'chat',
                    requestedBy: sender,
                    matchedMessage: body,
                });
            } else if (assistantToggle) {
                await this.sendMessages(page, await applyAssistantChatCommand(voiceAssistant, assistantToggle, sender));
            } else if (matchesChatCommand(body, details.helpCommand)) {
                // Answered whether or not transcription is paused: the list is how
                // someone finds out how to resume it.
                log.info('[chat-help] posting the chat command list');
                await this.sendMessages(page, chatHelpMessages(voiceAssistant));
            } else if (details.start && matchesChatCommand(body, details.pauseCommand)) {
                details.start = false;
                void recordTranscriptionPause(true, sender);
                log.info(details.pauseMessages[0]);
                await this.sendMessages(page, details.pauseMessages);
            } else if (!details.start && matchesChatCommand(body, details.startCommand)) {
                details.start = true;
                void recordTranscriptionPause(false, null);
                log.info(details.startMessages[0]);
                await this.sendMessages(page, details.startMessages);
                // Restart transcription if needed
                transcriptionService.startTranscription();
            } else {
                // Meeting chat, for the transcript; meeting-chat.ts decides
                // whether it is added (paused, private, a command in another
                // state, the setting).
                meetingChat.offer({
                    platform: 'zoom',
                    text: rawBody,
                    commandText: body,
                    sender,
                    id: messageId,
                    platformTime: time,
                    audience,
                    links,
                    attachments,
                });
            }
        };

        // The chat reader (zoom-chat-page.ts). Zoom draws the chat rows only
        // while its panel is open and closes the panel by itself, for one when
        // someone starts sharing their screen, so the rows are read by polling
        // whatever list is on the page, and the panel is reopened when the
        // toolbar shows it closed. A list Zoom does not mark the way the
        // selectors expect is looked for once by the AI resolver, and its
        // selector (cached as zoom.monitor.chatList) is read after the built-in ones.
        const chatSelectors = {
            lists: [...ZOOM_CHAT_SELECTORS.lists] as string[],
            rows: [...ZOOM_CHAT_SELECTORS.rows],
            container: ZOOM_CHAT_SELECTORS.container,
            imagePreview: ZOOM_CHAT_SELECTORS.imagePreview,
            fileCard: ZOOM_CHAT_SELECTORS.fileCard,
            fileName: ZOOM_CHAT_SELECTORS.fileName,
            fileSize: ZOOM_CHAT_SELECTORS.fileSize,
            watchMs: LATE_ATTACHMENT_WINDOW_MS,
            settleMs: ZOOM_CHAT_BASELINE_SETTLE_MS,
        };
        const listOnPage = async (): Promise<boolean> =>
            page
                .evaluate((lists: string[]) => lists.some((s) => !!document.querySelector(s)), chatSelectors.lists)
                .catch(() => false);
        if (!(await listOnPage()) && (await this.chatInputVisible(page))) {
            const found = await findElementWithFallback(
                page,
                [],
                {
                    intent: 'Zoom in-meeting chat panel scroll container that holds the list of chat messages',
                    platform: 'ZOOM',
                    step: 'zoom.monitor.chatList',
                },
                { maxRetries: 1, delayMs: 100 },
            );
            if (found) chatSelectors.lists.push(found.selector);
        }
        const panelKeeper = new ZoomChatPanelKeeper();
        let chatPollInFlight = false;
        let listMissingLogged = false;
        let readerLogged = false;
        // True while the consent flow shows the participants pane (below).
        let pauseChatKeeper: () => boolean = () => false;
        log.info('Listening for message changes (polling the chat list).');
        const chatPoll = setInterval(async () => {
            if (page.isClosed()) {
                clearInterval(chatPoll);
                return;
            }
            if (chatPollInFlight) return;
            chatPollInFlight = true;
            try {
                const panel = await page
                    .evaluate(zoomChatPanelStateInPage, {
                        openButton: ZOOM_CHAT_SELECTORS.openButton,
                        closeButton: ZOOM_CHAT_SELECTORS.closeButton,
                    })
                    .catch((): ZoomChatPanelState => 'unknown');
                if (!pauseChatKeeper() && panelKeeper.shouldReopen(panel, Date.now())) {
                    log.info('[zoom-chat] the chat panel is closed; reopening it to keep reading the chat');
                    let opened = false;
                    try {
                        const button = await page.$(ZOOM_CHAT_SELECTORS.openButton);
                        if (button) {
                            await humanClick(page, button);
                            const until = Date.now() + 3000;
                            while (!opened && Date.now() < until) {
                                await new Promise((r) => setTimeout(r, 300));
                                opened = await listOnPage();
                            }
                        }
                    } catch (err: any) {
                        log.warn(`[zoom-chat] reopening the chat panel failed: ${err?.message ?? err}`);
                    }
                    panelKeeper.attempted(Date.now(), opened);
                    if (!opened) {
                        log.warn(`[zoom-chat] the chat panel is still closed; next attempt in ${Math.round(panelKeeper.currentGapMs / 1000)}s`);
                    }
                }
                const reading = await page.evaluate(readZoomChatInPage, chatSelectors);
                if (!reading.listFound) {
                    if (!listMissingLogged && panel === 'open') {
                        listMissingLogged = true;
                        log.warn('[zoom-chat] the chat panel is open but no message list was found on the page');
                    }
                } else if (!readerLogged && !reading.baseline) {
                    readerLogged = true;
                    log.info('[zoom-chat] reading the meeting chat');
                }
                // One row at a time, in the order Zoom shows them, on purpose: a
                // slow reply (help, the exit messages) delays the next row and
                // the panel keeper, and keeps the replies in order.
                for (const row of reading.rows) {
                    await onChatRow(row.label, row.id, row.links, attachmentsOf(row));
                }
                // Attachments that appeared on a row after it was read (a pasted
                // image still uploading then), added to the line it became.
                for (const row of reading.late ?? []) {
                    const attachments = attachmentsOf(row);
                    if (!attachments?.length) continue;
                    const { sender, recipient, body, time } = parseZoomChatLabel(row.label);
                    meetingChat.offerLateAttachments({
                        platform: 'zoom',
                        text: body,
                        sender,
                        id: row.id,
                        platformTime: time,
                        audience: zoomChatAudience(recipient),
                        attachments,
                    });
                }
            } catch {
                /* the page is navigating or closing; read again next tick */
            } finally {
                chatPollInFlight = false;
            }
        }, ZOOM_CHAT_POLL_MS);

        // The meeting consent flow, when the meeting runs one (meeting-consent.ts).
        // The participants pane opens beside the chat. It is opened, read and
        // closed again for the participant list (at most once a minute, never
        // while a post or a screenshot holds chatLock), and opened, shot and
        // closed again for the consent evidence; each time, the chat is
        // checked afterwards and reopened if it has gone
        // (zoom-participants-pane.ts). The chat panel keeper above stands
        // aside while the pane is shown, so it does not swap the pane out.
        // Set once the meeting has ended, so the pane is not opened after it.
        let meetingOver = false;
        const participantsPane = new ZoomParticipantsPane(
            {
                listVisible: () => anyVisible(page, [...ZOOM_PARTICIPANTS_SELECTORS.list]),
                clickOpen: () => clickFirstVisible(page, [...ZOOM_PARTICIPANTS_SELECTORS.open]),
                clickClose: () => clickFirstVisible(page, [...ZOOM_PARTICIPANTS_SELECTORS.close]),
                read: () => page.evaluate(readZoomParticipantsInPage, ZOOM_PARTICIPANTS_SELECTORS).catch(() => null),
                chatVisible: () => this.chatInputVisible(page),
                openChat: () => this.openChatPanel(page).catch(() => false),
                active: () => !page.isClosed() && !meetingOver,
                ownNames: () => [details.scribeIdentity, details.lmaIdentity, details.scribeName],
            },
            this.chatLock,
            log,
        );
        pauseChatKeeper = () => participantsPane.paneOpen;
        let participantsOpened = { state: 'no-button' as 'open' | 'no-list' | 'no-button', openedHere: false };
        let chatBeforeParticipants = false;
        const evidencePanels = {
            // A no-op when the chat is open (openChatPanel never clicks then).
            showChat: () => this.openChatPanel(page),
            showParticipants: async () => {
                if (page.isClosed()) return false;
                if (participantsPane.guard.disabled) {
                    log.info('[consent] no participant-list screenshot: the participants pane is not opened again in this meeting.');
                    return false;
                }
                chatBeforeParticipants = await this.chatInputVisible(page);
                participantsOpened = await participantsPane.openPane();
                return participantsOpened.state === 'open';
            },
            restore: async () => {
                const opened = participantsOpened;
                participantsOpened = { state: 'no-button', openedHere: false };
                if (opened.state === 'no-button' && !participantsPane.paneOpen) {
                    await this.openChatPanel(page);
                    return;
                }
                await participantsPane.closePane(opened.openedHere, chatBeforeParticipants);
            },
        };
        attachMeetingConsent(page, {
            send: (messages) => this.sendMessages(page, messages),
            // Taken while no post is being typed, and a post waits for them.
            screenshots: (focus) => this.chatLock.run(() => captureMeetingPanels(page, evidencePanels, focus)),
            readRoster: () => participantsPane.readRoster(),
            leave: (objector) => {
                details.start = false;
                this.requestEnd({ reason: 'consent-objection', trigger: 'consent-objection', requestedBy: objector });
            },
        });

        // Start transcription if enabled (LMA behavior)
        if (details.start) {
            log.info(details.startMessages[0]);
            await this.sendMessages(page, details.startMessages);
            transcriptionService.startTranscription();
        }
        log.info('Waiting for meeting end.');
        let exitInfo: ExitInfo = { reason: 'unknown' };
        try {
            // Detect Zoom's own meeting-end UI: host ended the meeting, or the
            // VP was kicked. The dialog text differs between the two.
            // Only a dialog that holds Zoom's primary button and says the
            // meeting ended or the VP was removed counts; a primary button
            // anywhere else on the page is not an end (#1148).
            const zoomDialogPromise: Promise<ExitInfo> = page
                .waitForFunction(
                    (phrases: readonly string[]) => {
                        const buttons = document.querySelectorAll('button.zm-btn.zm-btn-legacy.zm-btn--primary.zm-btn__outline--blue');
                        for (const btn of buttons) {
                            const modal = btn.closest('.zm-modal, .zm-modal-legacy, .ReactModal__Content');
                            if (!modal) continue;
                            const text = modal.textContent?.toLowerCase() || '';
                            // Hand the matched dialog text back so we can
                            // distinguish "host ended" from "you were removed"
                            // without re-querying the DOM.
                            if (phrases.some((p) => text.includes(p))) return text;
                        }
                        return false;
                    },
                    // Playwright: 2nd positional is the page-function arg, options are 3rd.
                    ZOOM_END_DIALOG_PHRASES,
                    { timeout: details.meetingTimeout, polling: 1000 }
                )
                .then(async (handle) => {
                    const dialogText = (await handle.jsonValue()) as string;
                    return {
                        reason: zoomEndDialogReason(dialogText) ?? 'host-ended',
                        trigger: 'ZOOM_END_DIALOG',
                    } as ExitInfo;
                })
                // Swallow Target-closed / timeout when this branch is the
                // race loser and the page goes away during cleanup —
                // otherwise it surfaces as an unhandled rejection. Log the
                // underlying error so unexpected mid-meeting aborts are diagnosable.
                .catch((err): ExitInfo => {
                    log.warn(`[zoom-end-watcher] waitForFunction rejected (page closed=${page.isClosed()}): ${err?.name ?? ''} ${err?.message ?? err}`);
                    return { reason: 'page-closed', trigger: 'ZOOM_END_DIALOG_ABORTED' };
                });

            exitInfo = await Promise.race([this.endRequested, zoomDialogPromise]);
        } catch (error) {
            log.info('Meeting timed out.');
            exitInfo = { reason: 'meeting-timeout', trigger: 'meetingTimeout' };
        } finally {
            meetingOver = true;
            details.start = false;
            clearInterval(chatPoll);
            this.stopOverlayDismisser();
        }
        log.info(`Meeting ended (reason=${exitInfo.reason} trigger=${exitInfo.trigger ?? 'n/a'}).`);
        return exitInfo;
    }
}
