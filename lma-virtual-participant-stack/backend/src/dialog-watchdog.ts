/* eslint-disable @typescript-eslint/no-explicit-any */
/**
 * Background AI-driven watchdog that catches unknown modal dialogs across
 * the meeting lifecycle (sign-in / pre-join / waiting-room / in-meeting).
 *
 * Every ~5s it counts visible modals on the page. When the same modal stays
 * visible across two consecutive checks (i.e. our hardcoded auto-dismiss
 * handlers haven't dealt with it), it asks Claude (via vision + DOM
 * snapshot) to classify the dialog. The action depends on the type:
 *
 *   - CONSENT / RECORDING_NOTICE  → click the primary action (auto-dismiss),
 *                                  whatever the model said about needsHuman,
 *                                  but never one that joins without meeting
 *                                  audio. A camera/microphone dialog that cannot
 *                                  be answered safely is escalated. The rules
 *                                  are in dialog-decision.ts.
 *   - CAPTCHA / LOGIN_REQUIRED / SSO_REDIRECT / BLOCKED → escalate via
 *                                  setManualActionRequired so the React UI
 *                                  shows the VNC takeover banner. A sign-in
 *                                  prompt that the handler reports also
 *                                  offers a guest path (guestPathOffered) is
 *                                  left to the handler, which takes it.
 *   - OTHER                       → never clicked. Escalated only before
 *                                  the VP is in the meeting, and only when
 *                                  the model says a human is needed; once it
 *                                  has joined, left alone (dialog-decision.ts).
 *   - a removal or meeting-ended notice (classified BLOCKED or OTHER) → the
 *                                  end of the meeting, never a manual action;
 *                                  the handler is told through onMeetingOver.
 *
 * Once the meeting is over for the VP (meeting-phase.ts meetingOver: it has
 * ended, or its teardown has begun), the watchdog stands down: it classifies
 * nothing, and a classification already under way escalates nothing.
 *
 * Used by every platform handler (Zoom, Teams, Webex, Chime, Google Meet). The
 * platform-specific dialog selectors are passed in so we cover platform-
 * specific modal containers (`.zm-modal` for Zoom, `[data-tid="modal"]`
 * for Teams, etc.).
 */
import { Page } from 'playwright-core';
import { meetingJoined, meetingOver } from './meeting-phase.js';
import {
    analyzeUnknownDialog,
    isResolverEnabled,
    readActionText,
    scrollIntoViewAndClick,
} from './ai-dom-resolver.js';
import { details, type ExitReasonCode } from './details.js';
import { decideAfterClickFailure, decideDialogAction, recheckAfterDecision } from './dialog-decision.js';
import { createLogger } from './logger.js';

const log = createLogger('dialog-watchdog');

const COMMON_DIALOG_SELECTORS = [
    '[role="dialog"]',
    '[role="alertdialog"]',
    '.ReactModal__Content',
];
const PLATFORM_DIALOG_SELECTORS: Record<string, string[]> = {
    ZOOM: ['.zm-modal', '.zm-modal-legacy'],
    TEAMS: ['[data-tid="modal"]', '.fui-Dialog__surface'],
    WEBEX: ['.md-modal', '[role="dialog"][aria-modal="true"]'],
    CHIME: ['[data-test-id*="modal"]'],
    GOOGLE_MEET: ['[aria-modal="true"]'],
};

interface WatchdogOpts {
    platform: 'ZOOM' | 'TEAMS' | 'WEBEX' | 'CHIME' | 'GOOGLE_MEET';
    checkIntervalMs?: number;
    /** Slow cadence used once the page has been quiet (no new dialogs) for a
     *  while. Defaults to 4× the fast interval. The watchdog snaps back to the
     *  fast interval the moment a new dialog appears. */
    idleCheckIntervalMs?: number;
    /** Consecutive quiet checks before backing off to the slow cadence. */
    quietChecksBeforeBackoff?: number;
    stableChecksRequired?: number;
    manualActionTimeoutSec?: number;
    /**
     * Told when, after the join, a dialog says the VP was removed or the
     * meeting ended, so the handler can end as that exit. Optional: the
     * handlers' own end detection sees the same end.
     */
    onMeetingOver?: (reason: Extract<ExitReasonCode, 'removed-from-meeting' | 'host-ended'>) => void;
    /**
     * Asked when a dialog is classified LOGIN_REQUIRED: does the page offer to
     * join without signing in, which the handler chooses itself? When it says
     * yes, the prompt is not raised as a manual action. Optional: without it,
     * every sign-in prompt is raised.
     */
    guestPathOffered?: () => Promise<boolean>;
}

/**
 * Start the AI-driven dialog watchdog. Returns a stop function so callers
 * can cancel it on cleanup. Safe to call when the resolver is disabled —
 * it's a no-op in that case.
 *
 * Cadence is adaptive: the DOM scan runs at the fast interval (default 5s)
 * while dialogs are appearing or just after start, then backs off to the
 * idle interval (default 20s) once the page has been quiet for several
 * checks — most of a meeting. It snaps back to fast the instant a new modal
 * shows up. This keeps CAPTCHA/consent detection prompt while cutting the
 * steady-state DOM-scan rate (and its CPU) ~4× during a normal meeting.
 */
export function startDialogWatchdog(page: Page, opts: WatchdogOpts): () => void {
    if (!isResolverEnabled()) {
        return () => {};
    }
    const checkIntervalMs = opts.checkIntervalMs ?? 5000;
    const idleCheckIntervalMs = opts.idleCheckIntervalMs ?? checkIntervalMs * 4;
    const quietChecksBeforeBackoff = opts.quietChecksBeforeBackoff ?? 3;
    const stableChecksRequired = opts.stableChecksRequired ?? 2;
    const manualActionTimeoutSec = opts.manualActionTimeoutSec ?? 180;
    const selectors = [
        ...COMMON_DIALOG_SELECTORS,
        ...(PLATFORM_DIALOG_SELECTORS[opts.platform] || []),
    ];

    let consecutive = 0;
    let lastHandledHtml = '';
    let escalated = false;
    let quietChecks = 0;
    let stopped = false;
    let timer: NodeJS.Timeout | undefined;

    // One scan iteration. Returns true if a dialog was present this tick
    // (used to drive the adaptive cadence: any dialog → stay/return to fast).
    const tick = async (): Promise<boolean> => {
        if (meetingOver()) return false;
        const dialogs = await page.evaluate((sels: string[]) => {
            const set = new Set<Element>();
            for (const s of sels) document.querySelectorAll(s).forEach((e) => set.add(e));
            const visible: { html: string }[] = [];
            for (const el of Array.from(set)) {
                const r = (el as HTMLElement).getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                visible.push({ html: ((el as HTMLElement).outerHTML || '').slice(0, 200) });
            }
            return visible;
        }, selectors);

        if (dialogs.length === 0) {
            consecutive = 0;
            if (escalated) {
                escalated = false;
                if (details.invite.virtualParticipantId) {
                    const { createStatusManager } = await import('./status-manager.js');
                    await createStatusManager(details.invite.virtualParticipantId).clearManualAction();
                }
            }
            return false;
        }
        const fingerprint = dialogs.map((d) => d.html).join('|');
        if (fingerprint === lastHandledHtml) {
            return true;
        }
        consecutive += 1;
        if (consecutive < stableChecksRequired) return true;

        const analysis = await analyzeUnknownDialog(page, { platform: opts.platform });
        lastHandledHtml = fingerprint;
        consecutive = 0;
        if (!analysis) return true;
        log.info(`[dialog-watchdog ${opts.platform}] ${analysis.type}: ${analysis.message}`);

        const escalate = async (message: string): Promise<void> => {
            // The classification takes seconds; the meeting may have ended meanwhile.
            if (meetingOver()) {
                log.info(`[dialog-watchdog ${opts.platform}] the meeting is over; not escalating ${analysis.type}`);
                return;
            }
            log.info(`[dialog-watchdog ${opts.platform}] escalating ${analysis.type}: ${message}`);
            if (!details.invite.virtualParticipantId) return;
            const { createStatusManager } = await import('./status-manager.js');
            await createStatusManager(details.invite.virtualParticipantId).setManualActionRequired(
                analysis.type,
                message,
                manualActionTimeoutSec,
            );
            escalated = true;
        };

        const actionText = analysis.primaryActionSelector
            ? await readActionText(page, analysis.primaryActionSelector)
            : null;
        const guestPath =
            analysis.type === 'LOGIN_REQUIRED' && opts.guestPathOffered
                ? await opts.guestPathOffered().catch(() => false)
                : false;
        const decision = decideDialogAction(
            analysis,
            opts.platform,
            actionText,
            meetingJoined(),
            meetingOver(),
            guestPath,
        );
        if (recheckAfterDecision(decision, guestPath)) {
            // Not remembered as handled: classified again on a later tick, and
            // raised then if the prompt is still there without the guest path.
            lastHandledHtml = '';
            log.info(
                `[dialog-watchdog ${opts.platform}] the sign-in prompt also offers to join as a guest; the handler takes that path, so no manual action`,
            );
        }
        if (decision.kind === 'meeting-over') {
            log.info(`[dialog-watchdog ${opts.platform}] the dialog ends the meeting (${decision.reason}); not a manual action`);
            if (meetingJoined()) opts.onMeetingOver?.(decision.reason);
        } else if (decision.kind === 'click') {
            const ok = await scrollIntoViewAndClick(page, decision.selector);
            if (ok) {
                log.info(
                    `[dialog-watchdog ${opts.platform}] auto-dismissed via ${decision.selector} ("${actionText}")`,
                );
            } else {
                log.warn(`[dialog-watchdog ${opts.platform}] click failed on ${decision.selector}`);
                const after = decideAfterClickFailure(analysis, opts.platform, actionText);
                if (after.kind === 'escalate') await escalate(after.message);
            }
        } else if (decision.kind === 'escalate') {
            if (actionText) {
                log.info(
                    `[dialog-watchdog ${opts.platform}] not clicking ${analysis.primaryActionSelector} ("${actionText}")`,
                );
            }
            await escalate(decision.message);
        }
        return true;
    };

    const loop = async (): Promise<void> => {
        if (stopped || page.isClosed()) return;
        let hadDialog = false;
        try {
            hadDialog = await tick();
        } catch (err) {
            log.warn(`[dialog-watchdog ${opts.platform}] error:`, err);
        }
        // Adaptive cadence: any dialog this tick resets to fast; otherwise
        // count quiet ticks and back off to the idle interval once we've been
        // quiet long enough. This keeps detection prompt when something pops
        // up but cuts the steady-state scan rate during a normal meeting.
        if (hadDialog) {
            quietChecks = 0;
        } else if (quietChecks < quietChecksBeforeBackoff) {
            quietChecks += 1;
        }
        const nextDelay =
            quietChecks >= quietChecksBeforeBackoff ? idleCheckIntervalMs : checkIntervalMs;
        if (!stopped && !page.isClosed()) {
            timer = setTimeout(loop, nextDelay);
        }
    };

    timer = setTimeout(loop, checkIntervalMs);

    return () => {
        stopped = true;
        if (timer) clearTimeout(timer);
    };
}
