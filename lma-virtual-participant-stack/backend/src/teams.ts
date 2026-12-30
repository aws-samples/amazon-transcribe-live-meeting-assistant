/* eslint-disable @typescript-eslint/no-explicit-any */
import { ElementHandle, Page } from 'playwright-core';
import { noteMeetingJoined } from './meeting-phase.js';
import { LEAVE_PLANS, leaveByClicking } from './meeting-leave.js';
import { lastParticipantActivity, participantsActiveWithin } from './meeting-liveness.js';
import { decideHangupHidden, HANGUP_HIDDEN_POLL_MS, type HangupHiddenState } from './end-signals.js';

import { details, matchesEndCommand, matchesChatCommand, exitMessagesFor, ExitInfo, ExitReasonCode, MeetingInitOptions } from "./details.js";
import { recordTranscriptionPause } from './transcription-pause.js';
import { transcriptionService } from "./scribe.js";
import { createStatusManager } from "./status-manager.js";
import { voiceAssistant } from './voice-assistant.js';
import { applyAssistantChatCommand, parseAssistantChatCommand } from './assistant-toggles.js';
import { chatHelpMessages } from './chat-help.js';
import { attachMeetingConsent, meetingConsent } from './consent-runtime.js';
import { anyVisible, captureMeetingPanels, clickFirstVisible } from './consent-evidence.js';
import { parseChatQuestion, startChatAnswer } from './chat-ask.js';
import { noteSentChat } from './meeting-chat.js';
import { meetingChat } from './meeting-chat-runtime.js';
import type { IncomingChat } from './meeting-chat.js';
import { captureChatAttachmentsSetting } from './chat-attachments.js';
import {
    pageBlobFetcher,
    readTeamsChatAttachmentsInPage,
    TEAMS_ATTACHMENT_SELECTORS,
    teamsAttachmentChats,
} from './chat-attachments-page.js';
import { chatAddressing } from './chat-addressing.js';
import { simliAvatar } from './simli-avatar.js';
import { agentSpeakingDetector } from './agent-speaking-detector.js';
import { findElementWithFallback, classifyJoinState, isResolverEnabled } from './ai-dom-resolver.js';
import { startDialogWatchdog } from './dialog-watchdog.js';
import { humanClick, humanType, POSITIONAL_CLICK_TIMEOUT_MS } from './prejoin-actions.js';
import { cameraToggleState, CameraToggleState } from './blank-camera.js';
import { gotoMeetingPage, MEETING_HOST_PATTERNS } from './meeting-navigation.js';
import { teamsBrowserJoinUrl } from './meeting-clouds.js';
import { createLogger } from './logger.js';
import { reportTeamsJoined } from './teams-join-method.js';
import { TEAMS_CAPTIONS } from './caption-platforms.js';
import { startCaptionEvidence } from './caption-runtime.js';
import {
    chatWatchAction,
    AsyncLock,
    ChatCopyMerger,
    ScrapedChatMessage,
    composerHoldsMessage,
    isChatPaneButton,
    isLightMeetingsUrl,
    isComposeBox,
    isSendButton,
    PostTargetInfo,
    TEAMS_CHAT_TURNED_OFF_SELECTOR,
    TEAMS_CHAT_WATCH_MS,
    TEAMS_FAILED_MARKER_SETTLE_MS,
    TEAMS_FAILED_MESSAGE_RETRY_SELECTOR,
    teamsChatSender,
} from './teams-chat-pane.js';
import {
    parsePeopleTree,
    PEOPLE_READ_INTERVAL_MS,
    PEOPLE_TREE_WAIT_MS,
    peopleCloseVerdict,
    PeoplePaneGuard,
    PeopleTreeRow,
    readSettledPeopleTree,
    SettledPeopleTree,
    TEAMS_PEOPLE_BUTTON_SELECTORS,
    TEAMS_PEOPLE_ROLE_BADGE_SELECTOR,
    TEAMS_PEOPLE_TREE_SELECTOR,
} from './teams-people-pane.js';
import { FirstAttendeeWait } from './first-attendee-wait.js';

const log = createLogger('teams');

/** What one poll of the Teams roster badge told us. */
export type AttendeeReading =
    | { state: 'OK'; count: number }
    | { state: 'BADGE_MISSING' }
    /**
     * The badge could not be read, but the page still shows in-meeting chrome.
     * Evidence of a live meeting, so it vetoes the miss — for a bounded number of
     * consecutive polls, since Teams does not reliably remove that chrome when a
     * meeting ends. See `decideAttendeeAction`.
     */
    | { state: 'BADGE_MISSING_IN_MEETING' };

/** Debounced counters carried across polls. */
export interface AttendeeWatchdogState {
    consecutiveLonely: number;
    consecutiveMissing: number;
    /**
     * Missing-badge polls vetoed by in-meeting evidence. Load-bearing, not just
     * diagnostic: it is what spends the veto allowance.
     */
    suppressedMissing: number;
    /**
     * Consecutive polls with no readable badge, however they were classified.
     *
     * The backstop of last resort, and the only counter a veto cannot reset. The
     * other two are individually bounded, but a veto clears `consecutiveMissing`,
     * so an alternating sequence — a run of misses, then one poll where the chrome
     * happens to be visible — multiplies the two bounds together instead of adding
     * them: 14 misses per veto reaches 7.5 HOURS at the default cadence, which is
     * the #540 outcome by another route. This counter makes the ceiling additive
     * again for any interleaving of UNREADABLE polls.
     *
     * It does not bound a sequence containing readable badges, because a readable
     * badge clears it — deliberately, since a readable badge is a measurement. Note
     * the consequence: a badge that alternates between reading <=1 and being
     * unreadable reaches no exit at all, because each unreadable poll also clears
     * `consecutiveLonely`. That is unchanged from before this counter existed and is
     * tracked in GitHub #687; it is not something `unreadableRun` addresses.
     */
    unreadableRun: number;
}

/** Tunables for the Teams attendee watchdog, resolved once per meeting. */
export interface AttendeeWatchdogConfig {
    /** Cadence of the watchdog poll, in milliseconds. */
    pollMs: number;
    /** Consecutive genuine "<=1 attendee" readings before the meeting ends. */
    pollsBeforeEnd: number;
    /** Consecutive ABSENT-badge readings before the meeting ends. */
    pollsBeforeEndMissing: number;
    /**
     * How many consecutive polls in-meeting chrome may veto an absent badge
     * before the veto is spent and the absent badge counts again.
     *
     * The veto must be finite. Teams does not reliably remove its in-meeting
     * controls when a meeting ends: in the incident behind GitHub #540 the
     * hang-up button was still present and visible afterwards — that is exactly
     * why the `HANGUP_BUTTON_HIDDEN` watch, armed for the whole meeting, never
     * fired there. An unbounded veto would therefore restore #540, with the VP
     * recording video and holding a voice session until the four-hour meeting
     * timeout. Spending the veto keeps a long content share safe while leaving a
     * real backstop behind it.
     */
    maxSuppressedPolls: number;
}

/**
 * How old the People pane's count may be and still stand in for a missing
 * attendee badge: three of its one-a-minute reads, so one read skipped while
 * the chat pane is in use does not lose it.
 */
export const PEOPLE_COUNT_FRESH_MS = 3 * 60_000;

/** The People pane's last count for the watchdog, and when it was read. */
export type PeopleCountReading = { count: number; at: number } | null;

/**
 * What the Teams watchdog does about the People pane's count when the badge is
 * missing (light-meetings):
 * - `use` a count read under PEOPLE_COUNT_FRESH_MS ago that shows others
 *   present. Showing others, a stale count can only keep the VP in a meeting.
 * - `read` the pane again for a fresh count of one or fewer (others may have
 *   been admitted since; the VP must not leave alone on an old value), or for
 *   no fresh count at all when the caller may open the pane (`mayOpen`: no
 *   participant has spoken within PEOPLE_PANE_QUIET_MS).
 * - `read` it too when the badge was read on the previous poll and has just
 *   gone (`badgeJustLost`), whatever the last count showed: Teams has been
 *   seen to remove the badge when the VP is left alone (#1126), so a count
 *   from before that says nothing about now. A badge that comes and goes is
 *   still read at most once a PEOPLE_READ_INTERVAL_MS (PeoplePaneGuard).
 * - `none`: no usable count; the watchdog treats the badge as unreadable.
 */
export function peopleCountStep(
    last: PeopleCountReading,
    now: number,
    mayOpen: boolean,
    badgeJustLost: boolean = false,
): { action: 'use'; count: number } | { action: 'read' } | { action: 'none' } {
    if (badgeJustLost) return { action: 'read' };
    const fresh = last !== null && now - last.at <= PEOPLE_COUNT_FRESH_MS;
    if (fresh && last.count > 1) return { action: 'use', count: last.count };
    if (fresh || mayOpen) return { action: 'read' };
    return { action: 'none' };
}

/**
 * The count after the pane was asked to read again, given `countedAt`: the time
 * of the last pane reading of one or fewer that the watchdog has already
 * counted (null for none).
 *
 * The People pane has two readers, this watchdog and the consent flow's
 * participant list (readPeopleRoster, polled every 10 s), and the pane reads at
 * most once a PEOPLE_READ_INTERVAL_MS for both. So the read that follows a
 * request is usually the consent flow's, not the watchdog's own, and each
 * reading is counted once whoever asked for it (#1126):
 * - a count above one counts while it is fresh (PEOPLE_COUNT_FRESH_MS);
 * - a count of one or fewer counts once, on the first poll that sees it, while
 *   it is under a read interval (plus PEOPLE_READ_SLACK_MS) old;
 * - the same reading on a later poll is `hold`: the watchdog skips the poll, so
 *   one reading cannot decide "alone" by being seen on several polls, and an
 *   unreadable poll does not reset the lonely run. "Alone" is then decided on
 *   consecutive pane readings, about a minute apart.
 * - otherwise null: no usable count.
 */
export function peopleCountAfterRead(
    last: PeopleCountReading,
    countedAt: number | null,
    now: number,
): number | 'hold' | null {
    if (last === null) return null;
    const age = now - last.at;
    if (last.count > 1) return age <= PEOPLE_COUNT_FRESH_MS ? last.count : null;
    if (age > PEOPLE_READ_INTERVAL_MS + PEOPLE_READ_SLACK_MS) return null;
    return countedAt !== null && last.at <= countedAt ? 'hold' : last.count;
}

/**
 * The watchdog's side of peopleCountAfterRead: remembers which pane reading of
 * one or fewer it has counted, so the next poll holds on it rather than
 * counting it again, and the poll after a new reading counts that one.
 */
export class WatchdogPeopleCount {
    private countedAt: number | null = null;

    take(last: PeopleCountReading, now: number): number | 'hold' | null {
        const count = peopleCountAfterRead(last, this.countedAt, now);
        if (typeof count === 'number' && count <= 1 && last !== null) this.countedAt = last.at;
        return count;
    }
}

/**
 * The URLs and the words of the screens Teams shows when the VP is no longer in
 * the meeting: the meeting ended for everyone, the VP left or was removed, or
 * the call ended.
 *
 * A URL match ends the VP's session at once: Teams navigates there only when
 * the VP is out of the meeting. A phrase must be the whole of a line or of a
 * text node of the page (TEAMS_END_SCREEN_PHRASE_MAX_CHARS at most), as Teams'
 * own end screen shows it, so a meeting title or a notification that only
 * contains the words does not match; and it must be seen on two consecutive
 * watchdog polls (PostMeetingScreenConfirmation), so a passing notification
 * that is nothing but the words does not end the session either.
 */
export const TEAMS_POST_MEETING_URL = /\/postmeeting|\/meetingended|calling\/end/i;
const APOSTROPHE = "(?:'|’)";
/** A person's display name before "ended the meeting" and the like: no line breaks, at most 120 characters. */
const DISPLAY_NAME = '[^\\n]{1,120}?';
const wholeText = (body: string): RegExp => new RegExp(`^${body}[.!]?$`, 'i');
export const TEAMS_MEETING_ENDED_PHRASES: readonly RegExp[] = [
    wholeText(`you(?: have|${APOSTROPHE}ve)? left the meeting`),
    wholeText('(?:the|this) meeting (?:has )?(?:been )?ended'),
    wholeText(`${DISPLAY_NAME} (?:has|have) ended the meeting(?: for everyone)?`),
    wholeText(`${DISPLAY_NAME} ended the meeting for everyone`),
    wholeText('(?:meeting|call) ended'),
    wholeText(`you(?:${APOSTROPHE}?ve| have)? been removed from (?:the|this) meeting`),
    wholeText('you were removed from (?:the|this) meeting'),
    wholeText(`${DISPLAY_NAME} removed you from (?:the|this) meeting`),
    wholeText('(?:the|your) call (?:has )?ended'),
];

/** The longest line or text node the phrases are tried on; an end-screen heading is far shorter. */
export const TEAMS_END_SCREEN_PHRASE_MAX_CHARS = 200;

/** How many short, visible text nodes outside the excluded areas the post-meeting check keeps, at most. */
export const TEAMS_END_SCREEN_MAX_TEXT_NODES = 5_000;

/**
 * Where the participants' own words are on the page: the chat (its message
 * list and compose box), the People pane and the captions. Their text is left
 * out of the post-meeting check (postMeetingScreenMatch).
 */
export const TEAMS_END_SCREEN_EXCLUDED_SELECTORS: readonly string[] = [
    '#chat-pane-list',
    '[data-tid="message-pane-list-runway"]',
    '[data-tid="chat-pane-message-list"]',
    '[data-tid="chat-pane-compose-message-footer"]',
    '[data-tid="chat-bubble-message"]',
    '[data-tid="ckeditor"]',
    TEAMS_PEOPLE_TREE_SELECTOR,
    ...TEAMS_CAPTIONS.rootSelectors,
];

/**
 * How much of the page's text the post-meeting check reads. The whole visible
 * page, not its first few thousand characters: with the chat open, its
 * messages came first and a notice placed after them was never read.
 */
export const TEAMS_END_SCREEN_MAX_CHARS = 100_000;

/**
 * Runs in the page (page.evaluate), so it uses nothing from this module: the
 * page's URL, its visible text without the text of the `excluded` areas,
 * where participants' own words are (a chat message or a caption saying "the
 * meeting has ended" must not end the VP's session), up to `maxChars`, and the
 * short text nodes (up to `maxNodeChars`, at most `maxNodes` of them) of the
 * page's visible elements outside those areas. A node counts as visible as
 * innerText would: its element is rendered, not `visibility: hidden`, and,
 * where the browser can tell, not fully transparent.
 *
 * The areas are taken out of the text line by line: every line of the page
 * whose text is a line of an excluded area is dropped. An element's own
 * innerText can break lines differently at its edges from the same text inside
 * the body's, so removing it as one string would sometimes leave it in place.
 *
 * The text nodes are read as well as the lines because innerText runs an
 * inline heading and the button beside it into one line ("The meeting has
 * endedRejoin"), which a whole-line phrase would not match.
 */
export function teamsEndScreenTextInPage({
    excluded,
    maxChars,
    maxNodeChars,
    maxNodes,
}: {
    excluded: readonly string[];
    maxChars: number;
    maxNodeChars: number;
    maxNodes: number;
}): {
    url: string;
    text: string;
    nodes: string[];
} {
    const excludedLines = new Set<string>();
    for (const selector of excluded) {
        document.querySelectorAll(selector).forEach((el) => {
            for (const line of ((el as HTMLElement).innerText || '').split('\n')) {
                const trimmed = line.trim();
                if (trimmed) excludedLines.add(trimmed);
            }
        });
    }
    const text = (document.body?.innerText || '')
        .split('\n')
        .filter((line) => !excludedLines.has(line.trim()))
        .join('\n');
    const nodes: string[] = [];
    if (document.body && typeof document.createTreeWalker === 'function') {
        const excludedSelector = excluded.join(',');
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node && nodes.length < maxNodes; node = walker.nextNode()) {
            const value = (node.nodeValue || '').replace(/\s+/g, ' ').trim();
            if (!value || value.length > maxNodeChars) continue;
            const parent = node.parentElement;
            if (!parent || (excludedSelector && parent.closest(excludedSelector))) continue;
            if (typeof parent.checkVisibility === 'function') {
                if (!parent.checkVisibility({ visibilityProperty: true, opacityProperty: true })) continue;
            } else if (parent.getClientRects().length === 0) {
                continue;
            }
            nodes.push(value);
        }
    }
    return { url: window.location.href, text: text.slice(0, maxChars), nodes };
}

/**
 * Whether the page is one of Teams' post-meeting screens, from its URL, its
 * text without the chat, People pane and captions, and its short text nodes.
 * A phrase matches only the whole of a line or of a text node. Returns what
 * matched, for the log (`url:` or `text:` first), or null.
 */
export function postMeetingScreenMatch(url: string, text: string, nodes: readonly string[] = []): string | null {
    if (TEAMS_POST_MEETING_URL.test(url)) return `url:${url.slice(0, 120)}`;
    const candidates = [...text.split('\n'), ...nodes];
    for (const candidate of candidates) {
        const value = candidate.replace(/\s+/g, ' ').trim();
        if (!value || value.length > TEAMS_END_SCREEN_PHRASE_MAX_CHARS) continue;
        if (TEAMS_MEETING_ENDED_PHRASES.some((re) => re.test(value))) return `text:${value}`;
    }
    return null;
}

/**
 * The watchdog's decision on postMeetingScreenMatch's result, poll by poll:
 * - a URL match ends the session at once (`end`);
 * - a text match ends it only when the poll before matched too (`end`); the
 *   first is `confirming`, and the watchdog carries on with the attendee count
 *   for that poll;
 * - no match (or an unreadable page) is null and clears a pending text match.
 */
export class PostMeetingScreenConfirmation {
    private textSeen = false;

    observe(how: string | null): 'end' | 'confirming' | null {
        if (how === null) {
            this.textSeen = false;
            return null;
        }
        if (how.startsWith('url:')) return 'end';
        if (this.textSeen) return 'end';
        this.textSeen = true;
        return 'confirming';
    }
}

/** How late a pane read may be (a skipped turn while the chat is in use) before its count stops holding. */
export const PEOPLE_READ_SLACK_MS = 30_000;

/**
 * How long no participant may have spoken before the Teams watchdog opens the
 * People pane itself for a count when the badge is missing. Shorter than the
 * activity window (PARTICIPANT_ACTIVITY_WINDOW_MS, 10 min) on purpose: that
 * window decides whether an unreadable count counts toward leaving, and this
 * one only whether to look. A meeting whose last participant said goodbye and
 * left is checked about two minutes later, instead of ten.
 */
export const PEOPLE_PANE_QUIET_MS = 2 * 60_000;

/**
 * Defaults for the attendee watchdog.
 *
 * The two bounds are deliberately different sizes, and the asymmetry is the
 * whole point. A badge that is PRESENT and reads <=1 is a direct measurement:
 * ~60s of it means everyone really has gone. A badge that is ABSENT measures
 * nothing — Teams drops the roster button (and with it the count badge) from the
 * DOM whenever the meeting toolbar collapses, which happens routinely during
 * content share and full-screen layouts. A ~40s bound on that reading ended live
 * meetings mid-sentence while people were still speaking (GitHub #660), so the
 * missing-badge bound is minutes wide by default. (An operator who raises
 * VPPollsBeforeEnd to its maximum can invert that relationship; both remain
 * individually bounded, so the asymmetry is the shipped default rather than an
 * invariant.)
 *
 * A wide bound alone is not enough, though: nothing in the VP moves the pointer
 * once it is in the meeting, so a toolbar that auto-hides during a share can stay
 * hidden for as long as the share lasts — longer than any bound worth setting.
 * That is why an unreadable badge is first corroborated against the rest of the
 * in-meeting chrome (see `decideAttendeeAction`), and the bound below applies to
 * the case where the badge is unreadable AND that chrome is gone too, which is the
 * shape of a meeting that has actually ended.
 *
 * `maxSuppressedPolls` then bounds the corroboration itself, because the chrome
 * is not a reliable end-of-meeting signal either — see the field docs above. The
 * worst case in either direction is therefore finite: a share is safe for ~30
 * minutes at a stretch, and a meeting whose end Teams announces to nobody is left
 * ~35 minutes after the activity window (PARTICIPANT_ACTIVITY_WINDOW_MS, 10 min)
 * that follows the last participant speech, so ~45 minutes after it at the
 * default cadence. Both windows are capped at 30 minutes independently, so the
 * ceiling is about 70 minutes after the last speech for any settings at all —
 * reachable at the default cadence with the maximum count as well as at the
 * slowest cadence.
 */
export const DEFAULT_ATTENDEE_WATCHDOG_CONFIG: AttendeeWatchdogConfig = {
    pollMs: 20_000,
    pollsBeforeEnd: 3, // ~60s
    pollsBeforeEndMissing: 15, // ~5 min
    maxSuppressedPolls: 90, // ~30 min of content share
};

/**
 * Hard limits on the tunables, so no setting — mistyped or merely unwise — can be
 * worse than either bug this watchdog exists to prevent.
 *
 * `pollMs` is capped well below 2^31-1 because Node clamps a `setInterval` delay
 * above that to 1ms: an accidental extra digit would otherwise turn the watchdog
 * into a hot loop that hammers `page.evaluate` and burns through the whole
 * missing-badge bound in milliseconds. The poll counts are capped so that a
 * single extra zero cannot leave the VP effectively unbounded — the #540 shape,
 * where a VP held a voice session and uploaded video to the 8-hour ceiling.
 */
const WATCHDOG_LIMITS = {
    pollMs: { minimum: 1_000, maximum: 120_000 },
    polls: { minimum: 1, maximum: 90 },
    /**
     * Bounds on the WALL-CLOCK tolerance, not just on the individual values.
     * Both counts can be in range while their product is not, and the product is
     * what decides how long a VP outlives its meeting — or how short a share it
     * survives. The floor matters as much as the ceiling: at the documented
     * minimum cadence of 1000ms, 15 polls is 15 seconds, which is tighter than
     * the ~40s that caused GitHub #660 in the first place.
     */
    missingToleranceMs: { minimum: 4 * 60 * 1000, maximum: 30 * 60 * 1000 },
    /**
     * Bounds on how long an empty-but-readable roster is tolerated. The floor is
     * what stops `VPPollsBeforeEnd=1` at the minimum cadence from becoming a
     * one-second debounce — the #317/#318 shape, reachable from the parameters
     * page.
     */
    aloneToleranceMs: { minimum: 30 * 1000, maximum: 10 * 60 * 1000 },
    /** Ceiling on how long in-meeting chrome may veto an absent badge. */
    maxSuppressionMs: 30 * 60 * 1000,
} as const;

/**
 * Convert a wall-clock duration to whole polls at this cadence, at least one.
 *
 * Rounds in the direction that keeps the stated bound true: up when the duration is
 * a floor, down when it is a ceiling. `Math.round` for both would let a floor of
 * four minutes resolve to 3.87 and a ceiling of thirty to 30.97.
 */
const pollsFor = (ms: number, pollMs: number, bound: 'floor' | 'ceiling'): number =>
    Math.max(1, bound === 'floor' ? Math.ceil(ms / pollMs) : Math.floor(ms / pollMs));

/**
 * Read one integer tunable from the environment, falling back to the default
 * when it is unset, unparseable, or out of range.
 *
 * Operators need to be able to adjust these on a deployment that is hitting an
 * unusual Teams layout without rebuilding the VP container image, so they are
 * environment variables (fed by CloudFormation parameters) rather than baked-in
 * constants. Only plain digit strings are accepted: `Number()` alone would also
 * take `0x10`, `2e4` and `20000.0`, and a value that silently means something
 * other than it reads is worse here than a rejected one.
 */
function intFromEnv(
    raw: string | undefined,
    fallback: number,
    { minimum, maximum }: { minimum: number; maximum: number },
    variable: string,
): number {
    if (raw === undefined || raw.trim() === '') return fallback;
    const trimmed = raw.trim();
    const parsed = /^\d+$/.test(trimmed) ? Number(trimmed) : NaN;
    if (!Number.isSafeInteger(parsed) || parsed < minimum || parsed > maximum) {
        log.info(
            `Ignoring ${variable}="${raw}" ` +
                `(want a whole number from ${minimum} to ${maximum}) — using ${fallback}`,
        );
        return fallback;
    }
    return parsed;
}

/**
 * Hold a poll count inside a wall-clock window, and say so when it moves.
 *
 * Each value is individually range-checked already; the DURATION a count produces
 * at the configured cadence may still be out of bounds in either direction, and
 * that duration is what actually decides the behaviour. Both directions are logged
 * because an operator who sets 90 and gets 5 otherwise has nothing to explain it.
 */
function clampPolls(
    requested: number,
    pollMs: number,
    window: { minimum: number; maximum: number },
    variable: string,
): number {
    const resolved = Math.min(
        Math.max(requested, pollsFor(window.minimum, pollMs, 'floor')),
        pollsFor(window.maximum, pollMs, 'ceiling'),
    );
    if (resolved !== requested) {
        log.info(
            `Using ${resolved} polls for ${variable}, not ${requested}: at ${pollMs}ms per poll ` +
                `that keeps the tolerance between ${window.minimum}ms and ${window.maximum}ms`,
        );
    }
    return resolved;
}

/** Resolve the watchdog tunables from the VP task definition's environment. */
export function resolveAttendeeWatchdogConfig(
    env: Record<string, string | undefined> = process.env,
): AttendeeWatchdogConfig {
    const pollMs = intFromEnv(
        env.VP_ATTENDEE_POLL_MS,
        DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollMs,
        WATCHDOG_LIMITS.pollMs,
        'VP_ATTENDEE_POLL_MS',
    );
    // Bounded by wall clock in both directions, for the same reasons as the missing
    // bound below: 90 polls is three hours at the slowest cadence, and 1 poll is one
    // second at the fastest.
    const requestedAlone = intFromEnv(
        env.VP_POLLS_BEFORE_END,
        DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollsBeforeEnd,
        WATCHDOG_LIMITS.polls,
        'VP_POLLS_BEFORE_END',
    );
    const pollsBeforeEnd = clampPolls(requestedAlone, pollMs, WATCHDOG_LIMITS.aloneToleranceMs, 'VP_POLLS_BEFORE_END');
    const requestedMissing = intFromEnv(
        env.VP_POLLS_BEFORE_END_MISSING,
        DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollsBeforeEndMissing,
        WATCHDOG_LIMITS.polls,
        'VP_POLLS_BEFORE_END_MISSING',
    );
    const pollsBeforeEndMissing = clampPolls(
        requestedMissing,
        pollMs,
        WATCHDOG_LIMITS.missingToleranceMs,
        'VP_POLLS_BEFORE_END_MISSING',
    );
    return {
        pollMs,
        pollsBeforeEnd,
        pollsBeforeEndMissing,
        maxSuppressedPolls: pollsFor(WATCHDOG_LIMITS.maxSuppressionMs, pollMs, 'ceiling'),
    };
}

export type AttendeeDecision =
    | { action: 'continue' }
    | { action: 'end'; reason: ExitReasonCode; trigger: string; detail: string };

/**
 * Teams' pre-join display-name field validates against a fixed character set —
 * "letters, numbers, spaces, and these symbols: - ' . _ @" — and a name with
 * anything else in it blocks the join. The Display name setting is restricted
 * to that set (its schema in lma_config/schemas/virtual_participant.json), and
 * its default `LMA - {LMA_USER}` passes, so a configured name is shown on
 * Teams as it is on every other platform. What this still has to clean is the
 * user name filled in for `{LMA_USER}` ("Strahan, Bob", "José"), and a name
 * saved before the restriction, such as the earlier default
 * `LMA ({LMA_USER})`: `LMA (user)` becomes `LMA - user`, an accented letter
 * loses its accent, and anything else the field would reject is removed.
 * Teams-only: chat messages and every other platform accept those characters.
 */
export function sanitizeTeamsDisplayName(name: string): string {
    const cleaned = name
        .normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '')
        .replace(/\s*\(/g, ' - ')
        .replace(/\)/g, '')
        // eslint-disable-next-line no-useless-escape
        .replace(/[^A-Za-z0-9 \-'._@]/g, '')
        .replace(/\s{2,}/g, ' ')
        .trim();
    return /[A-Za-z0-9]/.test(cleaned) ? cleaned : 'LMA';
}

/**
 * Decide whether the meeting has ended, from one badge reading plus the running
 * counters.
 *
 * Extracted from the watchdog's setInterval so the decision is unit-testable —
 * the bug this fixes lived in a closure that no test could reach.
 *
 * BADGE_MISSING is the important case, and it has been wrong in both directions.
 * Teams removes the roster badge when the host ends the meeting, so a missing
 * badge is the *expected* state for the very event the watchdog exists to detect;
 * treating it as "unknown, never leave" meant no number of missing reads could
 * ever end the meeting, and the VP recorded video and held a voice session to the
 * 8-hour MicroVM ceiling (GitHub #540). But Teams also drops the badge during
 * ordinary in-meeting layouts, so a tight bound on it ends live meetings
 * mid-sentence (GitHub #317, #318, #660).
 *
 * A wider bound is not sufficient on its own, because the hidden toolbar that
 * takes the badge with it can stay hidden for the whole of a screen share. So the
 * caller corroborates an unreadable badge against the in-meeting chrome and
 * reports BADGE_MISSING_IN_MEETING when it is still there. That reading is
 * treated as evidence of a live meeting and resets the missing counter.
 *
 * The veto is SPENT rather than granted indefinitely, and that limit is the
 * safeguard against the opposite failure. Teams does not reliably tear its
 * in-meeting controls down when a meeting ends — in the incident behind #540 the
 * hang-up button was still present and visible afterwards, which is why the
 * `HANGUP_BUTTON_HIDDEN` watch never fired there — so "chrome is present" cannot
 * be trusted as proof of a live meeting for an unbounded time. After
 * `maxSuppressedPolls` consecutive vetoes the reading is treated as a plain miss
 * and the ordinary bound applies again. A readable badge resets the allowance, so
 * it is consecutive suppression that is limited, not suppression over the whole
 * meeting.
 *
 * `unreadableRun` closes the gap that leaves: because a veto clears
 * `consecutiveMissing`, an alternating sequence would otherwise multiply the two
 * bounds instead of adding them (14 misses per veto reached 7.5 hours). The run
 * counter ends the meeting at allowance + bound however the polls are classified.
 *
 * Note the corroboration can only ever make the watchdog more patient. If it is
 * wrong in the conservative direction — no chrome found while the meeting is in
 * fact live — the reading degrades to plain BADGE_MISSING and the wide bound
 * still applies, which is no worse than having no corroboration at all.
 *
 * The lonely and missing counters remain mutually exclusive: a reading is a
 * genuine count, a corroborated miss, or an uncorroborated miss, and each resets
 * the others.
 */
export function decideAttendeeAction(
    reading: AttendeeReading,
    state: AttendeeWatchdogState,
    config: AttendeeWatchdogConfig = DEFAULT_ATTENDEE_WATCHDOG_CONFIG,
    participantsActive: boolean = false,
): AttendeeDecision {
    // A participant spoke recently (meeting-liveness.ts): the meeting is live
    // whatever the page shows, so an unreadable count says nothing and starts no
    // run toward leaving. The bounds below then apply only to a meeting that is
    // unreadable AND silent, which is the shape of one that ended without an end
    // screen (#540). A readable count is decided as before, so the lonely exit
    // still works while people talk.
    if (reading.state !== 'OK' && participantsActive) {
        state.consecutiveMissing = 0;
        state.suppressedMissing = 0;
        state.unreadableRun = 0;
        state.consecutiveLonely = 0;
        return { action: 'continue' };
    }

    if (reading.state !== 'OK') {
        state.unreadableRun += 1;
        // Ceiling on the whole unreadable run, regardless of how it was classified
        // poll by poll. Without this the veto's reset of `consecutiveMissing` makes
        // the two bounds multiply rather than add.
        const runCeiling = config.maxSuppressedPolls + config.pollsBeforeEndMissing;
        if (state.unreadableRun >= runCeiling) {
            return {
                action: 'end',
                reason: 'removed-from-meeting',
                trigger: 'attendee-badge-missing',
                detail:
                    `no readable attendee count for ${state.unreadableRun} consecutive polls ` +
                    `(the ${config.maxSuppressedPolls}-poll in-meeting allowance is spent) — ` +
                    'the meeting has ended or the VP was removed',
            };
        }
    }

    if (reading.state === 'BADGE_MISSING_IN_MEETING') {
        state.suppressedMissing += 1;
        if (state.suppressedMissing <= config.maxSuppressedPolls) {
            state.consecutiveMissing = 0;
            // No count was read, so there is nothing to say about being alone —
            // don't let a share-hidden roster accrue toward the lonely exit either.
            state.consecutiveLonely = 0;
            return { action: 'continue' };
        }
        // Allowance spent. Chrome that has been present with no readable roster
        // for this long is no longer good evidence of a live meeting, so fall
        // through and count the reading as the plain miss it otherwise is.
        //
        // In practice the run ceiling above now fires first at every legal setting,
        // because pollsBeforeEndMissing <= maxSuppressedPolls (both are clamped by
        // the same 30-minute window). This branch is kept as the local statement of
        // the rule, so the invariant does not depend on that arithmetic holding
        // after a future edit to either window.
    }

    if (reading.state !== 'OK') {
        state.consecutiveMissing += 1;
        // Any unreadable poll clears the lonely run: an unreadable badge is not
        // evidence about how many people are present. This does mean that a badge
        // alternating between "<=1" and unreadable reaches NO exit — `unreadableRun`
        // does not cover it either, since a readable badge clears that too. Measured:
        // OK(1), OK(1), BADGE_MISSING repeating never ends. Unchanged from before
        // this change and tracked in GitHub #687; decaying this counter rather than
        // zeroing it is the likely fix.
        state.consecutiveLonely = 0;
        if (state.consecutiveMissing >= config.pollsBeforeEndMissing) {
            const vetoed = state.suppressedMissing > 0
                ? ` (in-meeting chrome vetoed ${Math.min(state.suppressedMissing, config.maxSuppressedPolls)} earlier polls)`
                : '';
            return {
                action: 'end',
                reason: 'removed-from-meeting',
                trigger: 'attendee-badge-missing',
                detail:
                    `no readable attendee count for ${state.consecutiveMissing} consecutive polls` +
                    `${vetoed} — the meeting has ended or the VP was removed`,
            };
        }
        return { action: 'continue' };
    }

    // A readable badge is unambiguous, so it restores the suppression allowance and
    // clears both miss counters: a meeting with several shares in it gets a fresh
    // allowance for each, while a single unbroken run of unreadable polls stays
    // bounded however those polls were classified.
    state.suppressedMissing = 0;
    state.consecutiveMissing = 0;
    state.unreadableRun = 0;
    if (reading.count > 1) {
        state.consecutiveLonely = 0;
        return { action: 'continue' };
    }

    state.consecutiveLonely += 1;
    if (state.consecutiveLonely >= config.pollsBeforeEnd) {
        return {
            action: 'end',
            reason: 'alone-in-meeting',
            trigger: 'attendees-left',
            detail: `count<=1 for ${state.consecutiveLonely} consecutive polls`,
        };
    }
    return { action: 'continue' };
}

/** What the chat reader found for one message besides its text; see __lmaScrapeMessages. */
interface TeamsChatRow {
    id?: string | null;
    author?: string | null;
    time?: string | null;
    links?: string[];
    history?: boolean;
    /** The author is the one on the heading Teams shows with the message (ChatCopyMerger). */
    authorFromHeading?: boolean;
}

export default class Teams {
    private endRequested: Promise<ExitInfo>;
    private requestEnd: (info: ExitInfo) => void = () => {};

    constructor() {
        this.endRequested = new Promise<ExitInfo>((resolve) => {
            this.requestEnd = resolve;
        });
    }

    // Candidate selectors for the Teams in-meeting chat compose box. Spans the
    // CKEditor-based composer (.ck-editor__editable / [contenteditable] with a
    // message-y aria-label) used by the v2 client and the light-meetings client.
    // The legacy `.ck-placeholder` is only the placeholder hint span and is
    // absent once anything is typed, so it's a poor primary — keep it last.
    private static readonly CHAT_INPUT_SELECTORS = [
        // The light-meetings compose box itself, as measured in live meetings.
        'div[role="textbox"][contenteditable="true"][data-tid="ckeditor"]',
        '[data-tid="ckeditor"] [contenteditable="true"]',
        'div[role="textbox"][contenteditable="true"][aria-label*="message" i]',
        'div[contenteditable="true"][data-tid="ckeditor-replyBox"]',
        '.ck-editor__editable[contenteditable="true"]',
        '.cke_editable[contenteditable="true"]',
        '.ck-placeholder',
    ];

    // Candidate selectors for the in-meeting toolbar button that OPENS the chat
    // panel, spanning the v2 client (#chat-button) and light-meetings / aria
    // variants. Teams' chat button is a toggle, so callers must pre-check that
    // the panel isn't already open before clicking (see restoreChat).
    private static readonly CHAT_BUTTON_SELECTORS = [
        '#chat-button',
        '[data-tid="chat-button"]',
        'button[data-tid="toggle-chat"]',
        'button[aria-label*="meeting chat" i]',
        'button[aria-label*="show conversation" i]',
        'button[aria-label*="chat" i]',
    ];

    // True when the chat compose box is present AND visible — the reliable
    // "panel is open" signal. Used to make restoreChat idempotent (the toolbar
    // button is a toggle: clicking an already-open panel would CLOSE it).
    private async chatInputVisible(page: Page): Promise<boolean> {
        return page
            .evaluate((sels: string[]) => {
                for (const s of sels) {
                    const el = document.querySelector(s) as HTMLElement | null;
                    if (!el) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return true;
                }
                return false;
            }, Teams.CHAT_INPUT_SELECTORS)
            .catch(() => false);
    }

    /** The meeting has ended; the chat watch stops. */
    private meetingOver = false;

    /** Teams shows "Chat is turned off for this meeting" in place of the compose box. */
    private chatTurnedOff = false;

    /**
     * Held by each post, each set of consent evidence screenshots and each
     * chat-watch check, so they never act on the chat pane at the same time
     * (see AsyncLock). restoreChat, sendMessagesNow and dumpSideRail expect
     * their caller to hold it and never take it themselves.
     */
    private readonly chatLock = new AsyncLock();

    /** When the People pane may be opened, and whether it may be at all (teams-people-pane.ts). */
    private readonly peopleGuard = new PeoplePaneGuard();

    /** The People pane is open for a reading or a screenshot; the chat reader skips its turn meanwhile. */
    private peoplePaneOpen = false;

    /** The People pane's list was found in a shape other than the one measured; logged once. */
    private peopleShapeReported = false;

    /**
     * Opens the People pane, unless it is open already. 'open' when its list
     * is on screen; 'no-tree' when the People button was clicked but no list
     * showed within PEOPLE_TREE_WAIT_MS (the caller still closes what the
     * click may have opened); 'no-button' when nothing was clicked. The caller
     * holds chatLock. Never throws.
     */
    private async openPeoplePane(page: Page): Promise<'open' | 'no-tree' | 'no-button'> {
        try {
            this.peoplePaneOpen = true;
            if (await anyVisible(page, [TEAMS_PEOPLE_TREE_SELECTOR])) return 'open';
            if (!(await clickFirstVisible(page, TEAMS_PEOPLE_BUTTON_SELECTORS))) {
                this.peoplePaneOpen = false;
                return 'no-button';
            }
            const until = Date.now() + PEOPLE_TREE_WAIT_MS;
            while (Date.now() < until) {
                if (await anyVisible(page, [TEAMS_PEOPLE_TREE_SELECTOR])) return 'open';
                await new Promise((r) => setTimeout(r, 250));
            }
            return (await anyVisible(page, [TEAMS_PEOPLE_TREE_SELECTOR])) ? 'open' : 'no-tree';
        } catch {
            return 'no-tree';
        }
    }

    /**
     * Closes the People pane with the People button (a toggle) when its list
     * is on screen, then makes sure the chat compose box is still there: when
     * it is not, and Teams has not turned the chat off, tries once to bring it
     * back (the toolbar chat button where there is one, then the People button
     * again), and when that fails stops opening the People pane for the rest
     * of the meeting. The caller holds chatLock. Never throws.
     */
    private async closePeoplePane(page: Page): Promise<void> {
        try {
            if (await anyVisible(page, [TEAMS_PEOPLE_TREE_SELECTOR])) {
                await clickFirstVisible(page, TEAMS_PEOPLE_BUTTON_SELECTORS);
                for (let i = 0; i < 8 && (await anyVisible(page, [TEAMS_PEOPLE_TREE_SELECTOR])); i += 1) {
                    await new Promise((r) => setTimeout(r, 250));
                }
            }
            const check = async () => ({
                composeVisible: await this.waitForChatInput(page, 2000),
                chatTurnedOff: await this.chatShownTurnedOff(page),
            });
            let verdict = peopleCloseVerdict(await check(), false);
            if (verdict === 'recover') {
                log.warn('[teams-people] the chat compose box is not on screen after the People pane was closed; trying once to bring it back.');
                let how: string | null = null;
                if (await this.restoreChat(page)) {
                    how = 'the toolbar chat button';
                } else if (await clickFirstVisible(page, TEAMS_PEOPLE_BUTTON_SELECTORS)) {
                    await new Promise((r) => setTimeout(r, 1500));
                    // The click may have opened the People pane again, rather
                    // than the chat: closed once more, and the chat looked for.
                    if (await anyVisible(page, [TEAMS_PEOPLE_TREE_SELECTOR])) {
                        await clickFirstVisible(page, TEAMS_PEOPLE_BUTTON_SELECTORS);
                    }
                    how = 'the People button';
                }
                verdict = peopleCloseVerdict(await check(), true);
                if (verdict === 'chat-open') log.always(`[teams-people] the chat compose box is back, after a click on ${how}.`);
            }
            if (verdict === 'chat-turned-off') void meetingConsent.noteChatTurnedOff();
            if (verdict === 'give-up') {
                this.peopleGuard.disable();
                // No count from the pane stands once it is not opened again,
                // including one a screenshot's reading just recorded.
                this.lastPeopleCount = null;
                log.always(
                    '[teams-people] the chat compose box did not come back after the People pane was closed; ' +
                        'the People pane is not opened again in this meeting, so the participant list is not read and not shown in the consent evidence.',
                );
                await this.dumpSideRail(page);
                // The chat is gone as surely as when Teams turns it off: nothing
                // more is posted, and the detail line says so in every mode.
                this.chatTurnedOff = true;
                void meetingConsent.noteChatTurnedOff();
                void meetingConsent.noteParticipantListLost();
            }
        } catch (e) {
            log.warn('[teams-people] closing the People pane failed (non-fatal):', e);
        } finally {
            this.peoplePaneOpen = false;
        }
    }

    /** The People pane's last "In this meeting (N)" count, and when it was read. */
    private lastPeopleCount: { count: number; at: number } | null = null;

    /** Which of those readings the attendee watchdog has counted (peopleCountAfterRead). */
    private readonly watchdogPeopleCount = new WatchdogPeopleCount();

    /**
     * The attendee count for the attendee watchdog when the badge is missing:
     * the People pane's, on the light-meetings client, while its last reading
     * is under PEOPLE_COUNT_FRESH_MS old. Null elsewhere, and when no list could
     * be read, so the watchdog falls back to its unreadable-count handling.
     *
     * Opening the pane has a cost: a close that cannot restore the chat turns
     * the VP's chat off for the meeting (closePeoplePane). So the pane is opened
     * here only when the badge has just gone (`badgeJustLost`), or when no fresh
     * count shows others present and then either after a quiet spell
     * (`mayOpen`) or to re-check a count of one or fewer; in every other case
     * the count last read is used as it is.
     */
    private async peopleCountForWatchdog(page: Page, mayOpen: boolean, badgeJustLost: boolean): Promise<number | 'hold' | null> {
        if (page.isClosed() || this.meetingOver || !isLightMeetingsUrl(page.url())) return null;
        const step = peopleCountStep(this.lastPeopleCount, Date.now(), mayOpen, badgeJustLost);
        if (step.action !== 'read') return step.action === 'use' ? step.count : null;
        await this.readPeopleRoster(page);
        return this.watchdogPeopleCount.take(this.lastPeopleCount, Date.now());
    }

    /**
     * The names the VP itself may be listed under in the People pane. The name
     * Teams shows for the VP is the one it joined under, which
     * sanitizeTeamsDisplayName may have changed from the configured one.
     */
    private ownPeopleNames(): string[] {
        return [details.lmaIdentity, details.scribeIdentity, details.scribeName, sanitizeTeamsDisplayName(details.scribeIdentity)];
    }

    /**
     * A settled list read with the pane open for a participant-list
     * screenshot: its count is used as a reading's would be, so the next
     * watchdog or consent request need not open the pane again.
     */
    private notePeopleSettled(settled: SettledPeopleTree): void {
        const reading = settled.rows ? parsePeopleTree(settled.rows, this.ownPeopleNames()) : null;
        if (!reading?.ok || this.peopleGuard.disabled) return;
        this.peopleGuard.noteRead(reading.names);
        this.lastPeopleCount = { count: reading.count, at: Date.now() };
        meetingConsent.noteAttendeeCount(reading.count);
        log.info(`[teams-people] People pane read for the participant-list screenshot: ${reading.count} in the meeting, the VP included; ${reading.names.length} other name(s) (read over ${(settled.openMs / 1000).toFixed(1)} s${settled.changed ? '; the list changed while the pane was open' : ''}).`);
    }

    /** The open People pane's list, as rows for parsePeopleTree; null when it is not on screen. Never throws. */
    private readPeopleRows(page: Page): Promise<PeopleTreeRow[] | null> {
        return page
            .evaluate(
                ({ tree, badge }) => {
                    const list = document.querySelector(tree);
                    if (!list) return null;
                    return Array.from(list.querySelectorAll('[role="treeitem"]')).slice(0, 300).map((item) => {
                        // Its own text: nested treeitems (a section's participants) left out.
                        const parts: string[] = [];
                        const walk = (node: Node): void => {
                            node.childNodes.forEach((child) => {
                                if (child.nodeType === Node.TEXT_NODE) parts.push(child.textContent || '');
                                else if (child instanceof Element && child.getAttribute('role') !== 'treeitem') walk(child);
                            });
                        };
                        walk(item);
                        const nameSpan = Array.from(item.querySelectorAll('span[title]')).find(
                            (span) => span.closest('[role="treeitem"]') === item && !span.closest(badge),
                        );
                        return {
                            level: Number(item.getAttribute('aria-level') || 0),
                            text: parts.join(' ').replace(/\s+/g, ' ').trim().slice(0, 200),
                            name: nameSpan?.getAttribute('title') || null,
                        };
                    });
                },
                { tree: TEAMS_PEOPLE_TREE_SELECTOR, badge: TEAMS_PEOPLE_ROLE_BADGE_SELECTOR },
            )
            .catch(() => null);
    }

    /**
     * The participant list for the consent flow (consent-runtime.ts,
     * readRoster), from the People pane on the light-meetings client: opened,
     * read until its list settles (readSettledPeopleTree, 4-10 s) and closed,
     * at most once every PEOPLE_READ_INTERVAL_MS
     * (the last list read answers the requests in between), only while no
     * post or screenshot holds the chat pane, and never once PeoplePaneGuard
     * is disabled. Its "In this meeting (N)" count goes to the consent flow as
     * the attendee count. Null, and the flow falls back to the attendee badge
     * and the names it has seen, when no list could be read.
     */
    private async readPeopleRoster(page: Page): Promise<string[] | null> {
        if (page.isClosed() || this.meetingOver || !isLightMeetingsUrl(page.url())) return null;
        const step = this.peopleGuard.next();
        if (step === 'off') return null;
        if (step === 'cached') return this.peopleGuard.cached;
        const ownNames = this.ownPeopleNames();
        return this.chatLock.runIfFree(async () => {
            const opened = await this.openPeoplePane(page);
            let rows: PeopleTreeRow[] | null = null;
            let settled: SettledPeopleTree | null = null;
            if (opened === 'open') {
                // Read until the list settles: the roster reaches the page only
                // while the pane is open, so the first list shown can be an old one.
                settled = await readSettledPeopleTree(() => this.readPeopleRows(page));
                rows = settled.rows;
            }
            if (opened !== 'no-button') await this.closePeoplePane(page);
            const reading = rows ? parsePeopleTree(rows, ownNames) : null;
            if (reading && !reading.ok && !this.peopleShapeReported) {
                this.peopleShapeReported = true;
                const headers = (rows ?? []).filter((row) => row.level === 1).map((row) => row.text.replace(/[^\p{L}\s()]/gu, '').slice(0, 40));
                log.always(`[teams-people] the People pane's list is not in the shape this VP reads (${reading.why}; section headers: ${headers.join(' | ') || 'none'}); its names are not used.`);
            }
            const names = reading?.ok ? reading.names : null;
            this.peopleGuard.noteRead(names);
            if (this.peopleGuard.disabled) return null;
            if (reading?.ok) {
                const over = settled ? ` (read over ${(settled.openMs / 1000).toFixed(1)} s${settled.changed ? '; the list changed while the pane was open' : ''})` : '';
                log.info(`[teams-people] People pane read: ${reading.count} in the meeting, the VP included; ${reading.names.length} other name(s)${over}.`);
                this.lastPeopleCount = { count: reading.count, at: Date.now() };
                meetingConsent.noteAttendeeCount(reading.count);
            } else {
                log.info(`[teams-people] no participant list read from the People pane (${opened === 'no-button' ? 'no People button' : opened === 'no-tree' ? `no list within ${PEOPLE_TREE_WAIT_MS / 1000} s` : 'list not readable'}).`);
            }
            return names;
        }, this.peopleGuard.cached);
    }

    /** The toolbar DOM has been logged because no way to the chat was found. */
    private toolbarDumped = false;

    // Brings the chat compose box on screen, the one place the VP tries to:
    // a no-op when it is already visible (the toolbar chat button is a toggle,
    // so re-clicking would close it); otherwise, on a client whose toolbar has
    // a chat button (isChatPaneButton), that button is clicked. The anonymous
    // light-meetings client has none, and its "More" menu has no chat item
    // (only settings and toggles such as "Show chat bubbles"), so that menu is
    // never opened and there the chat is not brought back once it is closed:
    // the VP opens the People pane only briefly and checks the chat after it
    // (closePeoplePane, which also calls this once to bring the chat back).
    // A further action belongs here once it has been confirmed
    // in a live meeting to open the chat pane. Returns whether the compose box
    // is visible. Never throws.
    private async restoreChat(page: Page): Promise<boolean> {
        try {
            if (await this.chatInputVisible(page)) return true;
            // The toolbar renders a moment after admission: wait up to ~4 s for
            // the compose box or a chat button.
            let toolbarButton: Awaited<ReturnType<Teams['chatPaneButton']>> = null;
            for (let i = 0; i < 8 && !toolbarButton; i += 1) {
                if (i > 0) await new Promise((r) => setTimeout(r, 500));
                if (await this.chatInputVisible(page)) return true;
                toolbarButton = await this.chatPaneButton(page);
            }
            if (toolbarButton) {
                log.info(`Opening chat panel (via toolbar selector: ${toolbarButton.selector}).`);
                await humanClick(page, toolbarButton.element);
                if (await this.waitForChatInput(page, 4000)) return true;
                log.warn('[teams-chat] the toolbar chat button was clicked, but no compose box appeared.');
                return false;
            }
            if (!this.toolbarDumped) {
                this.toolbarDumped = true;
                log.warn('[teams-chat] no chat compose box and no toolbar chat button; nothing else is clicked. Dumping the toolbar DOM once.');
                await this.dumpToolbarDom(page);
            }
            return false;
        } catch (e) {
            log.warn('Opening chat panel failed (non-fatal):', e);
            return false;
        }
    }

    // A visible toolbar button that shows the chat pane, or null. Only
    // CHAT_BUTTON_SELECTORS matches that isChatPaneButton accepts are taken,
    // so a menu item (such as "Show chat bubbles") or a hide/close/settings
    // control is never clicked. Never throws.
    private async chatPaneButton(page: Page): Promise<{ element: ElementHandle<Element>; selector: string } | null> {
        for (const selector of Teams.CHAT_BUTTON_SELECTORS) {
            try {
                for (const handle of await page.$$(selector)) {
                    if (!(await handle.isVisible())) continue;
                    const info = await handle.evaluate((el) => ({
                        aria: el.getAttribute('aria-label') || undefined,
                        title: el.getAttribute('title') || undefined,
                        text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40) || undefined,
                        role: el.getAttribute('role') || undefined,
                        inMenu: !!el.closest('[role="menu"], [role="menubar"]'),
                    }));
                    if (isChatPaneButton(info)) return { element: handle, selector };
                }
            } catch {
                /* try the next selector */
            }
        }
        return null;
    }

    // Waits up to `ms` for the chat compose box to be visible.
    private async waitForChatInput(page: Page, ms: number): Promise<boolean> {
        const until = Date.now() + ms;
        while (Date.now() < until) {
            if (await this.chatInputVisible(page)) return true;
            await new Promise((r) => setTimeout(r, 300));
        }
        return this.chatInputVisible(page);
    }

    // Diagnostic dump of what the side rail holds when the chat compose box is
    // gone: the panes and complementary regions on the right half of the
    // window, with their attributes. Logged once per meeting by the chat
    // watch; clicks nothing. Never throws.
    private async dumpSideRail(page: Page): Promise<void> {
        try {
            const panes = await page.evaluate(() => {
                const half = window.innerWidth / 2;
                return Array.from(
                    document.querySelectorAll('[role="complementary"], aside, [role="region"], [data-tid*="pane" i], [data-tid*="rail" i], [data-tid*="panel" i]'),
                )
                    .map((el) => {
                        const r = (el as HTMLElement).getBoundingClientRect();
                        return {
                            tag: el.tagName.toLowerCase(),
                            id: (el as HTMLElement).id || undefined,
                            tid: el.getAttribute('data-tid') || undefined,
                            role: el.getAttribute('role') || undefined,
                            aria: el.getAttribute('aria-label') || undefined,
                            x: Math.round(r.x),
                            w: Math.round(r.width),
                            h: Math.round(r.height),
                        };
                    })
                    .filter((p) => p.w > 0 && p.h > 0 && p.x + p.w > half)
                    .slice(0, 25);
            });
            log.info(`[teams-chat] [side-rail-dom] panes=${JSON.stringify(panes)}`);
        } catch (e) {
            log.warn('[teams-chat] [side-rail-dom] dump failed (non-fatal):', e);
        }
    }

    // A message that failed to send shows a "Retry" button in the chat. The VP
    // does not press it: whoever asked for the post (the consent notice, say)
    // posts again when it is told the post failed, so pressing Retry as well
    // would send the message twice. Before a post, every Retry button already
    // on screen is tagged as seen, so that afterwards only the failures of this
    // post are counted. Never throws.
    private async markFailedMessagesSeen(page: Page): Promise<number> {
        return page
            .evaluate((selector: string) => {
                let n = 0;
                for (const el of Array.from(document.querySelectorAll(selector))) {
                    if (!el.getAttribute('data-lma-seen')) {
                        el.setAttribute('data-lma-seen', '1');
                        n += 1;
                    }
                }
                return n;
            }, TEAMS_FAILED_MESSAGE_RETRY_SELECTOR)
            .catch(() => 0);
    }

    // How many failed-message Retry buttons have appeared since the last
    // markFailedMessagesSeen.
    private async newFailedMessageCount(page: Page): Promise<number> {
        return page
            .evaluate(
                (selector: string) =>
                    Array.from(document.querySelectorAll(selector)).filter((el) => !el.getAttribute('data-lma-seen'))
                        .length,
                TEAMS_FAILED_MESSAGE_RETRY_SELECTOR,
            )
            .catch(() => 0);
    }

    // The start of the message each new Retry button belongs to, as far as the
    // page shows it, for the log. Never throws.
    private async failedMarkerContext(page: Page): Promise<string[]> {
        return page
            .evaluate((selector: string) => {
                const out: string[] = [];
                for (const el of Array.from(document.querySelectorAll(selector))) {
                    if (el.getAttribute('data-lma-seen')) continue;
                    const row = el.closest('[data-mid], [data-tid="chat-pane-message"], [data-tid="chat-pane-item"], [role="listitem"]');
                    out.push(((row as HTMLElement | null)?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40));
                }
                return out;
            }, TEAMS_FAILED_MESSAGE_RETRY_SELECTOR)
            .catch(() => [] as string[]);
    }

    // Diagnostic dump of the in-meeting top toolbar buttons (chat/people/etc.)
    // so we can pin the real chat-toggle selector for the light-meetings client.
    // Best-effort, never throws.
    private async dumpToolbarDom(page: Page): Promise<void> {
        try {
            const btns = await page.evaluate(() => {
                const all = Array.from(document.querySelectorAll('button, [role="button"]'));
                return all
                    .map((el) => {
                        const r = (el as HTMLElement).getBoundingClientRect();
                        return {
                            id: (el as HTMLElement).id || undefined,
                            tid: el.getAttribute('data-tid') || undefined,
                            aria: el.getAttribute('aria-label') || undefined,
                            title: el.getAttribute('title') || undefined,
                            text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 30) || undefined,
                            vis: r.width > 0 && r.height > 0,
                            y: Math.round(r.y),
                        };
                    })
                    // Top-of-screen toolbar controls only (y < 200), visible.
                    .filter((b) => b.vis && b.y < 200);
            });
            log.info(`[toolbar-dom] top buttons=${JSON.stringify(btns)}`);
        } catch (e) {
            log.warn('[toolbar-dom] dump failed (non-fatal):', e);
        }
    }

    // Diagnostic dump of the chat MESSAGE-LIST DOM (container + a sample of
    // message rows with their attributes), so we can pin the real incoming-
    // message selectors for the anon light-meetings client and confirm the
    // end-command reader actually sees messages. Best-effort, never throws.
    private async dumpChatListDom(page: Page): Promise<void> {
        try {
            const info = await page.evaluate(() => {
                const attrs = (el: Element) => ({
                    tag: el.tagName.toLowerCase(),
                    id: (el as HTMLElement).id || undefined,
                    tid: el.getAttribute('data-tid') || undefined,
                    role: el.getAttribute('role') || undefined,
                    aria: el.getAttribute('aria-label') || undefined,
                    cls: ((el as HTMLElement).className?.toString?.() || '').slice(0, 80) || undefined,
                });
                const candidates = [
                    '#chat-pane-list',
                    '[data-tid="chat-pane-list"]',
                    '[data-tid="chat-pane-message-list"]',
                    '[data-tid="message-pane-list-runway"]',
                    '[data-tid="messages-list"]',
                    '[role="log"]',
                    '[data-tid="chat-pane"]',
                ];
                const containers = candidates
                    .map((s) => ({ s, el: document.querySelector(s) }))
                    .filter((c) => c.el)
                    .map((c) => ({ selector: c.s, ...attrs(c.el as Element) }));
                // Sample message-ish rows anywhere in the doc.
                const rows = Array.from(
                    document.querySelectorAll(
                        '[data-tid*="message" i], [role="heading"][aria-level="4"], .ui-chat__item, [id^="content-"]',
                    ),
                )
                    .slice(0, 8)
                    .map((el) => ({ ...attrs(el), text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 50) }));
                return { containers, rows };
            });
            log.info(`[chat-list-dom] containers=${JSON.stringify(info.containers)}`);
            log.info(`[chat-list-dom] sampleRows=${JSON.stringify(info.rows)}`);
        } catch (e) {
            log.warn('[chat-list-dom] dump failed (non-fatal):', e);
        }
    }

    // One-time diagnostic dump of the real in-meeting chat DOM. Teams' light-
    // meetings (anon) client uses different ids/classes than the full v2 client,
    // and our selector guesses kept missing the composer/send-button — so dump
    // the ground truth (every contenteditable + chat-region button with its
    // attributes) to the logs so we can pin exact selectors. Best-effort, never
    // throws. Logged once per send pass.
    private async dumpChatDom(page: Page, label: string): Promise<void> {
        try {
            const info = await page.evaluate(() => {
                const attrs = (el: Element) => ({
                    tag: el.tagName.toLowerCase(),
                    id: (el as HTMLElement).id || undefined,
                    tid: el.getAttribute('data-tid') || undefined,
                    role: el.getAttribute('role') || undefined,
                    aria: el.getAttribute('aria-label') || undefined,
                    ph: el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || undefined,
                    cls: ((el as HTMLElement).className?.toString?.() || '').slice(0, 120) || undefined,
                    vis: (() => {
                        const r = (el as HTMLElement).getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    })(),
                });
                const editables = Array.from(document.querySelectorAll('[contenteditable="true"], [role="textbox"], textarea')).map(attrs);
                const sendBtns = Array.from(
                    document.querySelectorAll(
                        'button[aria-label*="send" i], button[data-tid*="send" i], button[name*="send" i], [data-tid="newMessageCommands"] button',
                    ),
                ).map(attrs);
                // Buttons inside any open chat/conversation region.
                const chatRegion =
                    document.querySelector('[data-tid="chat-pane"], #chat-pane-list, [aria-label*="chat" i][role="complementary"], [data-tid="messageBody"]') ||
                    document.body;
                const regionBtns = Array.from(chatRegion.querySelectorAll('button')).slice(0, 25).map(attrs);
                return { editables, sendBtns, regionBtns };
            });
            log.info(`[chat-dom ${label}] editables=${JSON.stringify(info.editables)}`);
            log.info(`[chat-dom ${label}] sendButtons=${JSON.stringify(info.sendBtns)}`);
            log.info(`[chat-dom ${label}] chatRegionButtons=${JSON.stringify(info.regionBtns)}`);
        } catch (e) {
            log.warn(`[chat-dom ${label}] dump failed (non-fatal):`, e);
        }
    }

    // Post chat messages. Resilient and NON-FATAL: the VP is already admitted
    // and transcribing by the time this runs, so a chat failure must never abort
    // the join — we log and return.
    //
    // The Teams composer is CKEditor 5. execCommand('insertText') silently
    // failed: it mutates the contenteditable's VISIBLE DOM but does NOT fire the
    // input events CKEditor's internal MODEL listens to — model stayed empty,
    // the visible-text check passed (fooling us), and submit sent nothing. Fix:
    // insert the message via a synthetic 'paste' ClipboardEvent (CKEditor's
    // model consumes paste in ONE shot — instant, vs. the slow per-keystroke
    // page.keyboard.type() that made a long intro crawl in visibly), falling
    // back to keystrokes if the paste doesn't land. Submit by clicking the real
    // Send button (data-tid="newMessageCommands-send", confirmed via DOM dump);
    // the anon light-meetings composer does not reliably submit on Enter.
    //
    // Answers true only when every message left the composer and no new
    // failed-message Retry button appeared while posting; the consent flow
    // records its notice as posted only then.
    private async sendMessages(page: Page, messages: string[]): Promise<boolean> {
        // So the meeting chat capture knows these when it reads them back.
        noteSentChat(messages);
        // One post at a time, and never during a consent screenshot or a chat-watch check.
        return this.chatLock.run(() => this.sendMessagesNow(page, messages));
    }

    private async sendMessagesNow(page: Page, messages: string[]): Promise<boolean> {
        let all = true;
        // The light-meetings composer reads back empty after a paste that did
        // land (seen in a live meeting: the messages were posted), so there an
        // empty readback is submitted rather than taken as a failed post.
        const emptyReadbackPosts = isLightMeetingsUrl(page.url());
        try {
            if (this.chatTurnedOff || (await this.chatShownTurnedOff(page))) {
                log.info(`[teams-chat] the meeting chat is turned off for the VP; ${messages.length} message(s) not posted.`);
                return false;
            }
            if (!(await this.restoreChat(page))) {
                log.warn(`[teams-chat] the chat compose box is not on screen; ${messages.length} message(s) not posted.`);
                return false;
            }
            const earlierFailures = await this.markFailedMessagesSeen(page);
            if (earlierFailures > 0) {
                log.warn(`[teams-chat] ${earlierFailures} earlier chat message(s) show as failed to send; not retried.`);
            }
            const found = await findElementWithFallback(
                page,
                Teams.CHAT_INPUT_SELECTORS,
                {
                    intent: 'Microsoft Teams in-meeting chat compose input area (contenteditable message box)',
                    platform: 'TEAMS',
                    step: 'teams.chat.input',
                    useScreenshot: true,
                },
                { maxRetries: 6, delayMs: 500 },
            );
            if (!found) {
                await this.dumpChatDom(page, 'no-input');
                log.warn('Could not locate Teams chat input — skipping message post (non-fatal).');
                return false;
            }
            log.info(`Teams chat input resolved via ${found.source} selector: ${found.selector}`);
            if (!isComposeBox(await this.postTargetInfo(found.element))) {
                log.warn(`[teams-chat] the element resolved as the compose box (${found.source} selector ${found.selector}) is not editable; ${messages.length} message(s) not posted.`);
                return false;
            }
            for (const message of messages) {
                if (!message.trim()) continue;
                // Focus + click the composer so the caret is inside it.
                try {
                    await found.element.evaluate((el) => {
                        const n = el as HTMLElement;
                        n.scrollIntoView({ block: 'center' });
                        n.focus();
                    });
                    await found.element.click({ timeout: 5000 }).catch(() => {
                        /* contenteditable focus above is enough; click is best-effort */
                    });
                    // Insert the whole message at once via a synthetic paste.
                    // CKEditor consumes the 'paste' ClipboardEvent and updates its
                    // model in one shot — instant, vs. ~1 key/CDP-roundtrip with
                    // keyboard.type() which made a long intro crawl in visibly.
                    // (execCommand('insertText') is NOT usable here — it skips the
                    // input pipeline CKEditor listens to; see the prior fix.)
                    const pasted = await found.element
                        .evaluate((el, text) => {
                            const node = el as HTMLElement;
                            node.focus();
                            try {
                                const dt = new DataTransfer();
                                dt.setData('text/plain', text as string);
                                const evt = new ClipboardEvent('paste', {
                                    clipboardData: dt,
                                    bubbles: true,
                                    cancelable: true,
                                });
                                node.dispatchEvent(evt);
                                return true;
                            } catch {
                                return false;
                            }
                        }, message)
                        .catch(() => false);
                    // Give the editor a tick to apply the paste, then check it
                    // landed; if not, fall back to real keystrokes (delay:0 is the
                    // fastest reliable keystroke path).
                    await new Promise((r) => setTimeout(r, 120));
                    const afterPaste = await found.element
                        .evaluate((el) => ((el as HTMLElement).innerText || el.textContent || '').trim())
                        .catch(() => '');
                    // On light-meetings a paste that landed reads back empty too, so
                    // typing it again there would put the message in twice.
                    const pasteUnseen = pasted && afterPaste.length === 0 && emptyReadbackPosts;
                    if (pasteUnseen) {
                        log.info('[teams-chat] the pasted message cannot be read back on the light-meetings client; not typing it again.');
                    } else if (!pasted || !composerHoldsMessage(afterPaste, message)) {
                        // Keystrokes go wherever the focus is, and a space or
                        // Enter on a focused toolbar button presses it, so they
                        // are typed only into the focused compose box.
                        if (await this.composerFocused(found.element)) {
                            log.info(`Paste insert did not land (pasted=${pasted}) — typing with keystrokes.`);
                            await page.keyboard.type(message, { delay: 0 });
                        } else {
                            log.info(`Paste insert did not land (pasted=${pasted}), and the compose box does not have the focus — not typing.`);
                        }
                    }
                } catch (e) {
                    log.warn('Chat composer typing failed (non-fatal), skipping rest:', e);
                    return false;
                }
                // Verify the text actually entered the composer before submitting.
                const typed = await found.element
                    .evaluate((el) => ((el as HTMLElement).innerText || el.textContent || '').trim().slice(0, 120))
                    .catch(() => '');
                const ok = composerHoldsMessage(typed, message);
                log.info(`Composer content after insert: ${typed.length} characters (matches=${ok}).`);
                if (!ok && typed.length === 0 && emptyReadbackPosts) {
                    log.info('[teams-chat] the compose box reads empty on the light-meetings client, where a pasted message reads so too; submitting it.');
                } else if (!ok) {
                    // An empty (or wrong) compose box is not a post: it is not
                    // submitted, and the batch is reported as not posted, so
                    // the consent flow posts its notice again rather than
                    // recording it. Text that did land is cleared so the next
                    // attempt starts from an empty box.
                    log.warn(`[teams-chat] the message did not reach the compose box (${typed.length} characters there); not submitting it, and ${messages.length} message(s) reported as not posted.`);
                    if (typed.length > 0 && (await this.composerFocused(found.element))) {
                        await page.keyboard.press('ControlOrMeta+A').catch(() => undefined);
                        await page.keyboard.press('Backspace').catch(() => undefined);
                    }
                    return false;
                }

                // Submit. Click the real Send button (primary), fall back to
                // Enter in the focused compose box. Then verify the composer
                // cleared (message left the box).
                const holdsMessage = (): Promise<boolean> =>
                    found.element
                        .evaluate((el) => (el as HTMLElement).innerText || el.textContent || '')
                        .then((text) => composerHoldsMessage(text, message))
                        .catch(() => false);
                const sent = await this.clickSendButton(page);
                if (!sent) {
                    log.info('Send button not found — falling back to Enter key.');
                    await this.pressEnterInComposer(page, found.element);
                }
                await new Promise((resolve) => setTimeout(resolve, 500));
                const stillThere = await holdsMessage();
                if (stillThere) {
                    log.info('Composer still holds text after submit — retrying Enter once.');
                    await this.pressEnterInComposer(page, found.element);
                    await new Promise((resolve) => setTimeout(resolve, 400));
                    const stuck = await holdsMessage();
                    if (stuck) {
                        all = false;
                        log.warn('The message is still in the composer after Enter — not posted.');
                    }
                } else {
                    log.info('Chat message submitted (composer cleared).');
                }
                await new Promise((resolve) => setTimeout(resolve, 150));
            }
            let failedNow = await this.newFailedMessageCount(page);
            if (failedNow > 0) {
                // A Retry button can show while a message is still being sent
                // (TEAMS_FAILED_MARKER_SETTLE_MS): only one still there after
                // the wait counts.
                log.info(`[teams-chat] ${failedNow} Retry button(s) right after posting (${(await this.failedMarkerContext(page)).join(' | ') || 'no message text readable'}); checking again in ${TEAMS_FAILED_MARKER_SETTLE_MS / 1000} s.`);
                await new Promise((resolve) => setTimeout(resolve, TEAMS_FAILED_MARKER_SETTLE_MS));
                failedNow = await this.newFailedMessageCount(page);
            }
            if (failedNow > 0) {
                all = false;
                log.warn(`[teams-chat] ${failedNow} message(s) show as failed to send.`);
            } else {
                log.info('[teams-chat] no message shows as failed to send.');
            }
            if (await this.chatShownTurnedOff(page)) {
                // Turned off while posting: what was submitted after it went nowhere.
                all = false;
                log.warn('[teams-chat] the meeting chat was turned off for the VP while posting; the batch is reported as not posted.');
            }
            return all;
        } catch (e) {
            log.warn('sendMessages failed (non-fatal — VP remains in meeting):', e);
            return false;
        }
    }

    /**
     * Whether Teams shows "Chat is turned off for this meeting" in place of the
     * compose box; remembered once it does, as the VP cannot turn it back on.
     */
    private async chatShownTurnedOff(page: Page): Promise<boolean> {
        if (this.chatTurnedOff) return true;
        const shown = await page
            .locator(TEAMS_CHAT_TURNED_OFF_SELECTOR)
            .count()
            .then((n) => n > 0)
            .catch(() => false);
        if (shown) {
            this.chatTurnedOff = true;
            log.always('[teams-chat] Teams shows "Chat is turned off for this meeting": the VP cannot post or read chat messages for the rest of the meeting.');
        }
        return shown;
    }

    // Click the chat "Send" button. The anon light-meetings client does NOT
    // reliably submit on Enter, so this is the primary submit path. Confirmed
    // selector from the in-meeting DOM dump: data-tid="newMessageCommands-send".
    // Returns whether a click was dispatched.
    private async clickSendButton(page: Page): Promise<boolean> {
        try {
            const found = await findElementWithFallback(
                page,
                [
                    'button[data-tid="newMessageCommands-send"]',
                    'button[name="send"]',
                    'button[aria-label*="send" i]',
                    'button[data-tid*="send" i]',
                ],
                {
                    intent: 'Microsoft Teams chat "Send" button that submits the typed message (paper-plane icon, label "Send").',
                    platform: 'TEAMS',
                    step: 'teams.chat.send',
                },
                { maxRetries: 4, delayMs: 300 },
            );
            if (!found) return false;
            if (found.source !== 'primary' && !isSendButton(await this.postTargetInfo(found.element))) {
                log.warn(`[teams-chat] the resolver's Send button (${found.selector}) is not labelled Send; not clicking it.`);
                return false;
            }
            await humanClick(page, found.element);
            return true;
        } catch {
            return false;
        }
    }

    // What is read of an element before a post types into it or clicks it.
    private async postTargetInfo(element: ElementHandle<Element>): Promise<PostTargetInfo> {
        return element
            .evaluate((el) => ({
                editable: (el as HTMLElement).isContentEditable,
                role: el.getAttribute('role') || undefined,
                aria: el.getAttribute('aria-label') || undefined,
                title: el.getAttribute('title') || undefined,
                tid: el.getAttribute('data-tid') || undefined,
                name: el.getAttribute('name') || undefined,
                text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40) || undefined,
            }))
            .catch(() => ({}));
    }

    // Whether the keyboard focus is in the compose box.
    private async composerFocused(element: ElementHandle<Element>): Promise<boolean> {
        return element
            .evaluate((el) => !!document.activeElement && (el === document.activeElement || el.contains(document.activeElement)))
            .catch(() => false);
    }

    // Presses Enter only while the compose box has the focus: elsewhere Enter
    // would press whatever control is focused.
    private async pressEnterInComposer(page: Page, element: ElementHandle<Element>): Promise<void> {
        if (await this.composerFocused(element)) {
            await page.keyboard.press('Enter');
        } else {
            log.info('[teams-chat] the compose box does not have the focus; not pressing Enter.');
        }
    }

    // Route one incoming chat message through the command logic. Called by the
    // message poll loop (previously an exposed `messageChange` function fed by a
    // MutationObserver — replaced by polling because the anon chat list is
    // virtualized and the v2 message-node shape doesn't exist there). Handles:
    // end command ("LMA leave/end"), pause/resume, and transcript capture.
    // The sender is the author Teams shows on the message's heading
    // (teamsChatSender, light-meetings only). A message without one, and one
    // already in the chat when the VP got in, has no sender.
    private async handleIncomingMessage(page: Page, rawMessage: string, row: TeamsChatRow = {}): Promise<void> {
        if (!rawMessage) return;
        const sender = teamsChatSender(row);
        // Which LMA VP the message is for, when there are several
        // (chat-addressing.ts). The row's author is used here, as for the
        // capture: only to tell another VP's messages and name. One for another
        // VP, or the bare "LMA" with several here, is meeting chat only.
        // A Teams meeting chat has no private messages.
        const route = chatAddressing.route(rawMessage, row.author ?? null, 'everyone');
        if (!route.act) {
            meetingChat.offer({
                platform: 'teams',
                text: rawMessage,
                commandText: route.text,
                sender: row.author ?? null,
                id: row.id ?? null,
                platformTime: row.time ?? null,
                audience: 'everyone',
                links: row.links,
                history: row.history,
            });
            return;
        }
        // Read with its address reduced to "LMA".
        const message = route.text;
        // A consent reply, or "LMA start" while consent is withheld. A consent
        // with no sender is not recorded (meeting-consent.ts).
        if (await meetingConsent.handleChat(sender, message, undefined, { id: row.id ?? null, platformTime: row.time ?? null })) return;
        // Checked ahead of pause/resume so an assistant-mode toggle lands
        // whether or not transcription is paused; the two vocabularies are
        // disjoint.
        const assistantToggle = parseAssistantChatCommand(message);
        // Answered in the background, so the next message is not held up.
        // Messages with no sender share one rate limit.
        const chatQuestion = assistantToggle ? null : parseChatQuestion(message);
        // Not a branch of the chain below, so the question is still recorded as
        // meeting chat.
        if (chatQuestion) {
            void startChatAnswer(chatQuestion, sender, 'teams', async (messages, answered) => {
                await this.sendMessages(page, messages);
                // The meeting assistant's answer, not a notice, is added to the
                // transcript when the question was (meeting-chat.ts),
                // which is offered with the row's author and id.
                if (answered) {
                    meetingChat.offerAnswer(
                        { platform: 'teams', text: rawMessage, sender: row.author ?? null, id: row.id ?? null },
                        messages,
                    );
                }
            });
        }
        if (matchesEndCommand(message)) {
            log.info(`LMA Virtual Participant has been asked to leave by ${sender || 'a participant'} (message of ${String(message ?? '').length} characters)`);
            try {
                await this.sendMessages(page, exitMessagesFor(sender));
            } catch (e) {
                // Best effort — fall through to ending the meeting.
                log.warn('Could not send goodbye message:', e);
            }
            details.start = false;
            // Hand off to the wait-for-meeting-end race; the orchestrator's
            // cleanup chain in index.ts owns the browser close.
            this.requestEnd({
                reason: 'end-command',
                trigger: 'chat',
                requestedBy: sender,
                matchedMessage: message,
            });
        } else if (assistantToggle) {
            await this.sendMessages(page, await applyAssistantChatCommand(voiceAssistant, assistantToggle, sender));
        } else if (matchesChatCommand(message, details.helpCommand)) {
            // Answered whether or not transcription is paused: the list is how
            // someone finds out how to resume it.
            log.info('[chat-help] posting the chat command list');
            await this.sendMessages(page, chatHelpMessages(voiceAssistant));
        } else if (details.start && matchesChatCommand(message, details.pauseCommand)) {
            details.start = false;
            void recordTranscriptionPause(true, sender);
            log.info(details.pauseMessages[0]);
            await this.sendMessages(page, details.pauseMessages);
        } else if (!details.start && matchesChatCommand(message, details.startCommand)) {
            details.start = true;
            void recordTranscriptionPause(false, null);
            log.info(details.startMessages[0]);
            await this.sendMessages(page, details.startMessages);
        } else {
            // Meeting chat, for the transcript (meeting-chat.ts decides), with
            // the author read from the message's row.
            meetingChat.offer({
                platform: 'teams',
                text: rawMessage,
                commandText: message,
                sender: row.author ?? null,
                id: row.id ?? null,
                platformTime: row.time ?? null,
                // A Teams meeting chat is one thread everyone in the meeting reads.
                audience: 'everyone',
                links: row.links,
                history: row.history,
            });
        }
    }

    /**
     * Robust "are we inside the meeting?" check for Teams. Anonymous joins run
     * in the lightweight "light-meetings" client whose in-meeting DOM differs
     * from the full v2 client, and Teams renames its ids/classes across
     * versions — so relying on a single selector (the old `#chat-button`)
     * strands the VP even though it was admitted (avatar visible, but the
     * admission poll never matched). Check a BROAD set of in-meeting signals
     * spanning both clients, and treat the pre-join "Join now" button still
     * being visible as a hard "not in yet". Any positive in-meeting signal
     * counts. Wrapped in .catch so a navigation-destroyed context (the
     * light-meetings → full-client hop right after admission) reads as "not yet"
     * instead of throwing out of the poll loop.
     */
    private async isInMeeting(page: Page): Promise<boolean> {
        return (await this.inMeetingSignal(page)) !== null;
    }

    /**
     * As `isInMeeting`, but returns the selector that matched (or null).
     *
     * The attendee watchdog uses this rather than the boolean because "some
     * in-meeting chrome is present" is the reason it keeps a VP in a meeting whose
     * roster it cannot read, and when that turns out to be wrong the one thing
     * needed to diagnose it is WHICH of these signals was still there. Left/right
     * rail buttons on the full client, for instance, outlive a meeting in a way
     * the meeting stage does not.
     */
    private async inMeetingSignal(page: Page): Promise<string | null> {
        return page
            .evaluate(() => {
                // Still on the pre-join screen? Then definitely not in-meeting.
                const onPrejoin = document.querySelector('[data-tid="prejoin-join-button"]');
                if (onPrejoin) {
                    const r = (onPrejoin as HTMLElement).getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return null;
                }

                const visible = (sel: string): boolean => {
                    const el = document.querySelector(sel) as HTMLElement | null;
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const inMeetingSignals = [
                    '#chat-button',                              // v2 client chat toggle
                    '#hangup-button',                           // leave/hangup control
                    '#roster-button',                           // participants/people panel
                    'button[data-inp="roster-button"]',
                    '#custom-view-button',                      // view switcher
                    '#microphone-button',                       // in-meeting mic toggle
                    '#video-button',                            // in-meeting camera toggle
                    '[data-tid="toggle-mute"][data-tid]',       // light-meetings in-call mute
                    '[data-tid="calling-toolbar"]',             // light-meetings call toolbar
                    '[data-tid="call-roster"]',
                    '[data-tid="chat-button"]',
                    '[data-tid="hangup-button"]',
                    '[data-tid="modern-stage-wrapper"]',        // speaker/gallery stage
                    '[data-tid="callingScreen"]',
                    'button[aria-label*="leave" i]',
                    'button[aria-label*="hang up" i]',
                    'button[aria-label*="chat" i]',
                    'button[aria-label*="people" i]',
                ];
                return inMeetingSignals.find(visible) ?? null;
            })
            .catch(() => null);
    }

    /**
     * Resolves when the hang-up button has been hidden and no other in-meeting
     * control has been visible for HANGUP_HIDDEN_CONFIRM_POLLS checks (#1148).
     *
     * Playwright counts a missing element as hidden, so the button alone being
     * hidden is not an end: a toolbar that collapses or re-renders hides it in a
     * live meeting. The end screens remove the whole call UI, which is what
     * the confirmation waits for. Rejects at `deadline`, like the
     * waitForSelector it replaces, so the race reports the meeting timeout.
     */
    private async watchHangupHidden(page: Page, deadline: number): Promise<ExitInfo> {
        const state: HangupHiddenState = { confirmations: 0 };
        let chromeReported: string | null = null;
        for (;;) {
            const remaining = deadline - Date.now();
            if (remaining <= 0 || page.isClosed() || this.meetingOver) throw new Error('hang-up watch stopped');
            await page.waitForSelector('#hangup-button', { state: 'hidden', timeout: remaining });
            for (;;) {
                if (Date.now() >= deadline || page.isClosed() || this.meetingOver) throw new Error('hang-up watch stopped');
                const hangupVisible = await page
                    .locator('#hangup-button')
                    .first()
                    .isVisible()
                    .catch(() => false);
                const inMeetingSignal = hangupVisible ? null : await this.inMeetingSignal(page);
                const action = decideHangupHidden({ hangupVisible, inMeetingSignal }, state);
                if (action === 'end') {
                    log.info(`[teams-end] the hang-up button and every in-meeting control have been hidden for ${state.confirmations} checks; the meeting has ended.`);
                    return { reason: 'host-ended', trigger: 'HANGUP_BUTTON_HIDDEN' };
                }
                if (action === 'visible') break;
                if (action === 'chrome-present' && chromeReported !== inMeetingSignal) {
                    chromeReported = inMeetingSignal;
                    log.info(`[teams-end] the hang-up button is hidden but ${inMeetingSignal} is visible; the meeting is still on screen, not leaving.`);
                }
                await new Promise((resolve) => setTimeout(resolve, HANGUP_HIDDEN_POLL_MS));
            }
            chromeReported = null;
        }
    }

    /**
     * Leave the meeting with the platform's own Leave control, so the meeting
     * stops listing the VP before the browser closes (meeting-leave.ts).
     */
    public async leaveMeeting(page: Page): Promise<boolean> {
        return leaveByClicking(page, LEAVE_PLANS.TEAMS);
    }

    public async initialize(page: Page, opts: MeetingInitOptions = {}): Promise<ExitInfo> {
        // Forward the speaker/attendee observers' in-page `DEBUG:` logs (and the
        // speakerChange signal) to CloudWatch — they otherwise go nowhere, and
        // they're useful for diagnosing in-meeting attribution on the anon client.
        page.on('console', (msg) => {
            const t = msg.text();
            if (t.startsWith('DEBUG:') || t.includes('speakerChange')) {
                log.info(`Browser: ${t}`);
            }
        });
        // Teams has no heavy credentialled sign-in phase, so bring the Simli
        // avatar up now (timing unchanged from before the deferral refactor).
        if (opts.prepareAvatar) await opts.prepareAvatar();
        // AI-driven dialog watchdog runs for the entire meeting lifecycle —
        // sign-in pages, pre-join, waiting-room, and in-meeting. Catches
        // recording-consent / language-interpretation / bot-detection /
        // CAPTCHA / SSO / "stay signed in?" / etc. dialogs that the
        // hardcoded selector list can't classify. CONSENT-class dialogs
        // are auto-dismissed; CAPTCHA/BLOCKED/LOGIN_REQUIRED escalates to
        // MANUAL_ACTION_REQUIRED so the user can clear it via VNC.
        startDialogWatchdog(page, { platform: 'TEAMS' });

        // Push a human-readable sub-step into the JOINING status so the long
        // join span (navigate → redirect chain → prejoin → admission → chat)
        // doesn't look frozen in the UI — mirrors the Zoom handler. Best-effort,
        // no-op without a vpId, never throws or blocks the join.
        const substep = async (message: string): Promise<void> => {
            if (!details.invite.virtualParticipantId) return;
            try {
                await createStatusManager(details.invite.virtualParticipantId).setJoiningSubstep(message);
            } catch {
                /* best-effort progress */
            }
        };

        await substep('Entering the meeting room…');
        try {
            log.info("Getting meeting link.");
            await gotoMeetingPage(
                page,
                // On the meeting's own cloud: commercial (and GCC), GCC High
                // or DoD (meeting-clouds.ts).
                teamsBrowserJoinUrl(details.invite.meetingId, details.invite.meetingPassword),
                MEETING_HOST_PATTERNS.teams,
                'teams-join',
            );
        } catch {
            log.warn("Your scribe was unable to join the meeting.");
            return { reason: 'never-joined', trigger: 'pre-join:goto-failed' };
        }

        // For an anonymous join, Teams does NOT land on the pre-join screen
        // immediately. It first fires a silent SSO probe (which fails with
        // AADSTS50058 for an anon session), then bounces the main frame through
        // /dl/launcher/launcher.html and /light-meetings/launch?lightExperience=true
        // before the lightweight web pre-join UI finally renders. This redirect
        // storm takes several seconds, during which the DOM is empty. Wait for
        // network to go idle so we don't start polling (and fire the AI fallback
        // against a blank page) mid-redirect. Best-effort — the long retry
        // budget below is the real backstop.
        try {
            await page.waitForLoadState('networkidle', { timeout: 30000 });
        } catch {
            // networkidle can legitimately never settle on the Teams SPA; the
            // findElementWithFallback retry loop handles the wait either way.
        }

        await substep('Loading the meeting join screen…');
        log.info("Entering name.");
        // Candidate selectors span both the v2 client and the lightweight anon
        // ("light-meetings") client that anonymous joins are routed into.
        // useScreenshot lets the AI fallback recover even when the DOM snapshot
        // is momentarily empty mid-redirect. The retry budget (60 × 1s = 60s)
        // must outlast the silent-SSO → launcher → light-meetings redirect chain
        // and the heavy SPA load; it stays well under waitingTimeout (5 min).
        const nameRes = await findElementWithFallback(
            page,
            [
                '[data-tid="prejoin-display-name-input"]',
                '#prejoin-display-name',
                'input[data-tid="prejoin-display-name-input"]',
            ],
            {
                intent: 'Teams pre-join screen display-name input field',
                platform: 'TEAMS',
                step: 'teams.join.name',
                useScreenshot: true,
            },
            { maxRetries: 60, delayMs: 1000 },
        );
        if (!nameRes) {
            log.warn('Could not locate Teams display-name input — aborting join');
            return { reason: 'never-joined', trigger: 'pre-join:no-name-input' };
        }
        // humanType focuses the field in the DOM and types via the keyboard,
        // bypassing Playwright's actionability/pointer-events hit-test. The
        // Teams light-meetings pre-join floats a transient shroud over the form
        // while it finishes hydrating, and a plain ElementHandle.type() throws
        // "failed pointer_events check: element is covered by <unknown>". Clear
        // first, then verify the value landed and re-type once (the shroud can
        // swallow the first keystroke burst), mirroring the Zoom handler.
        const displayName = sanitizeTeamsDisplayName(details.scribeIdentity);
        if (displayName !== details.scribeIdentity) {
            log.info(
                `Display name "${details.scribeIdentity}" contains characters Teams rejects — joining as "${displayName}".`,
            );
        }
        await nameRes.element.evaluate((el: Element) => {
            const i = el as HTMLInputElement;
            i.focus();
            i.value = '';
        });
        await humanType(page, nameRes.element, displayName);
        const typedName = await nameRes.element.evaluate(
            (el: Element) => (el as HTMLInputElement).value || '',
        );
        if (typedName !== displayName) {
            log.warn(
                `Display-name value mismatch (expected "${displayName}", got "${typedName}") — clearing and re-typing.`,
            );
            await nameRes.element.evaluate((el: Element) => {
                const i = el as HTMLInputElement;
                i.focus();
                i.value = '';
            });
            await humanType(page, nameRes.element, displayName);
        }
        // The field already holds focus from humanType, so press Enter via the
        // keyboard (no pointer hit-test) to commit any name autocomplete.
        await page.keyboard.press('Enter');

        // Only click mute button if voice assistant is NOT enabled
        if (!voiceAssistant.isEnabled()) {
            await new Promise((resolve) => setTimeout(resolve, 250));
            log.info("Clicking mute button.");
            const muteRes = await findElementWithFallback(
                page,
                ['[data-tid="toggle-mute"]'],
                {
                    intent: 'Teams pre-join screen microphone mute toggle',
                    platform: 'TEAMS',
                    step: 'teams.join.muteToggle',
                },
                { maxRetries: 10, delayMs: 500 },
            );
            if (muteRes) await humanClick(page, muteRes.element);
        } else {
            log.info('Voice assistant enabled - skipping mute button for agent audio');
        }

        await new Promise((resolve) => setTimeout(resolve, 250));
        if (simliAvatar.isConnected()) {
            log.info("Simli avatar active - keeping video ON for avatar camera.");
            // Don't click the video toggle - leave it on so Simli avatar shows
        } else {
            log.info("Clicking video button to turn off.");
            const videoRes = await findElementWithFallback(
                page,
                ['[data-tid="toggle-video"]'],
                {
                    intent: 'Teams pre-join screen camera/video toggle',
                    platform: 'TEAMS',
                    step: 'teams.join.videoToggle',
                },
                { maxRetries: 10, delayMs: 500 },
            );
            if (videoRes) {
                // Click only when the camera is on or its state cannot be read
                // (the previous unconditional click). With the blank camera
                // (blank-camera.ts) Teams can show it either way, and clicking
                // an already-off toggle would turn the camera on.
                const state = await videoRes.element
                    .evaluate((el: Element) => ({
                        ariaChecked: el.getAttribute('aria-checked'),
                        ariaPressed: el.getAttribute('aria-pressed'),
                        checked:
                            typeof (el as HTMLInputElement).checked === 'boolean'
                                ? (el as HTMLInputElement).checked
                                : null,
                        ariaLabel: el.getAttribute('aria-label'),
                        title: el.getAttribute('title'),
                    }))
                    .then(cameraToggleState)
                    .catch((): CameraToggleState => 'unknown');
                if (state === 'off') {
                    log.info('Video is already off, skipping click.');
                } else {
                    log.info(`Video toggle state: ${state} - clicking to turn it off.`);
                    await humanClick(page, videoRes.element);
                }
            }
        }

        await new Promise((resolve) => setTimeout(resolve, 250));
        await substep('Setting up audio and video…');
        log.info("Clicking join button.");
        const joinRes = await findElementWithFallback(
            page,
            ['[data-tid="prejoin-join-button"]'],
            {
                intent: 'Teams pre-join screen primary "Join now" button',
                platform: 'TEAMS',
                step: 'teams.join.joinButton',
            },
            { maxRetries: 10, delayMs: 500 },
        );
        if (!joinRes) {
            log.warn('Could not locate Teams Join button — aborting');
            return { reason: 'never-joined', trigger: 'pre-join:no-join-button' };
        }
        // humanClick bypasses the pointer_events hit-test that fails when Teams
        // floats a transient overlay over the "Join now" button.
        await humanClick(page, joinRes.element);

        // Wait for potential CAPTCHA with longer timeout
        log.info("Checking for CAPTCHA...");
        await new Promise((resolve) => setTimeout(resolve, 250));
        
        try {
            const captchaElement = await page.waitForSelector(
                '[data-tid="HIP-Captcha-Image"]',
                { timeout: 5000 }
            );
            
            if (captchaElement) {
                log.info("CAPTCHA detected! Waiting for manual resolution...");
                log.info("Please solve the CAPTCHA in the VNC viewer.");
                
                // Notify frontend that manual action is required
                if (details.invite.virtualParticipantId) {
                    const statusManager = createStatusManager(details.invite.virtualParticipantId);
                    await statusManager.setManualActionRequired(
                        'CAPTCHA',
                        'CAPTCHA detected. Please solve the CAPTCHA in the VNC viewer.',
                        120
                    );
                }
                
                // Wait for CAPTCHA to be solved (join button to disappear or chat to appear)
                await Promise.race([
                    page.waitForSelector('[data-tid="prejoin-join-button"]', {
                        state: 'hidden',
                        timeout: 120000 // 2 minutes for manual CAPTCHA solving
                    }),
                    page.waitForSelector('#chat-button', {
                        timeout: 120000,
                        state: 'visible'
                    })
                ]);
                
                log.info("CAPTCHA appears to be resolved, continuing...");
                await new Promise((resolve) => setTimeout(resolve, 250));
                
                // Clear manual action notification after CAPTCHA is resolved
                if (details.invite.virtualParticipantId) {
                    const statusManager = createStatusManager(details.invite.virtualParticipantId);
                    await statusManager.clearManualAction();
                }
            }
        } catch (error) {
            log.info("No CAPTCHA detected or CAPTCHA timeout, continuing...");
        }

        await substep('Waiting to be admitted to the meeting…');
        // Poll for any in-meeting signal rather than a single waitForSelector on
        // a brittle id. The old `#chat-button` wait both (a) missed the
        // light-meetings anon client (different DOM than the full v2 client) and
        // (b) THREW early — not timed out — when the post-CAPTCHA navigation from
        // light-meetings into the full client destroyed its execution context,
        // so an actually-admitted VP (avatar visible) reported "not admitted"
        // after ~50s. Mirror the Zoom admission poll: fast CSS heuristic every
        // 1.5s, backed by Claude's vision join-state classifier every 30s (so a
        // Teams DOM rename can't strand us), with MANUAL_ACTION deadline grace.
        const POLL_INTERVAL_MS = 1500;
        const startWait = Date.now();
        const baseDeadline = startWait + details.waitingTimeout;
        const MANUAL_ACTION_GRACE_MS = 5 * 60 * 1000;
        const AI_CHECK_INTERVAL_MS = 30_000;
        let lastAiCheck = Date.now();
        let lastProgressBump = Date.now();
        let admitted = false;
        const sm = details.invite.virtualParticipantId
            ? createStatusManager(details.invite.virtualParticipantId)
            : null;
        while (true) {
            if (page.isClosed()) break;
            try {
                if (await this.isInMeeting(page)) {
                    admitted = true;
                    break;
                }
            } catch {
                /* ignore — page may be navigating (light-meetings → full client) */
            }
            if (isResolverEnabled() && Date.now() - lastAiCheck > AI_CHECK_INTERVAL_MS) {
                lastAiCheck = Date.now();
                try {
                    const verdict = await classifyJoinState(page, { platform: 'TEAMS' });
                    if (verdict) {
                        log.info(`[teams] AI join-state check: ${verdict.state} — ${verdict.reason}`);
                        if (verdict.state === 'in-meeting') {
                            log.info('[teams] AI confirms we are in the meeting (CSS heuristic missed it) — proceeding.');
                            admitted = true;
                            break;
                        }
                        if (verdict.state === 'error') {
                            log.warn(`[teams] AI detected an error/blocked screen during admission wait: ${verdict.reason}`);
                            return { reason: 'never-joined', trigger: 'pre-join:ai-error-screen' };
                        }
                    }
                } catch (e) {
                    log.warn('[teams] AI join-state check failed (non-fatal):', e);
                }
            }
            // Keep the JOINING detail fresh so the long admission wait never
            // looks frozen. Skip while MANUAL_ACTION is active (CAPTCHA banner).
            if (Date.now() - lastProgressBump > 20000) {
                lastProgressBump = Date.now();
                const secs = Math.round((Date.now() - startWait) / 1000);
                const current = sm ? await sm.getCurrentStatus().catch(() => null) : null;
                if (current !== 'MANUAL_ACTION_REQUIRED') {
                    await substep(`Waiting to be admitted to the meeting… (${secs}s — host may need to admit the participant)`);
                }
            }
            // Extend the deadline while a manual action (CAPTCHA) is being solved
            // in VNC, so the wait doesn't expire mid-solve.
            let extended = false;
            if (sm && Date.now() > baseDeadline) {
                try {
                    const current = await sm.getCurrentStatus();
                    if (current === 'MANUAL_ACTION_REQUIRED' && Date.now() < baseDeadline + MANUAL_ACTION_GRACE_MS) {
                        extended = true;
                    }
                } catch {
                    /* couldn't read status; fall through */
                }
            }
            if (Date.now() > baseDeadline && !extended) {
                log.info("Your scribe was not admitted into the meeting.");
                return { reason: 'never-joined', trigger: 'pre-join:not-admitted' };
            }
            await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
        }
        if (!admitted) {
            log.info("Your scribe was not admitted into the meeting.");
            return { reason: 'never-joined', trigger: 'pre-join:not-admitted' };
        }
        // Admitted: from here the dialog watchdog treats unclassified dialogs as in-meeting (meeting-phase.ts).
        noteMeetingJoined();

        // Admitted — we are in the meeting and about to start transcribing.
        // Mark JOINED FIRST, before any chat/intro work. Everything below
        // (opening the chat panel, posting the intro, switching to speaker view)
        // is best-effort cosmetics: the VP is already a successful participant,
        // so a failure in any of it must NEVER flip the join to FAILED. This is
        // exactly the bug that bit us — a non-visible chat element threw "failed
        // visible check" and aborted an otherwise-successful join.
        if (details.invite.virtualParticipantId) {
            const statusManager = createStatusManager(details.invite.virtualParticipantId);
            await statusManager.setJoined();
        }
        // Which Teams join got the VP in (this one, or ACS), in the log and on
        // the VP row; it also says when this join took over from a refused
        // ACS join (teams-join-method.ts).
        await reportTeamsJoined('browser');

        // The platform's live captions, as evidence for naming voices and for
        // spoken consent replies (caption-runtime.ts): turned on now, before anything is posted, and
        // hidden from the picture. Every attempt clicks the More menu under
        // the chat lock: the first one runs before the chat pane is opened,
        // and the retries, a minute apart once transcribing, run after it is
        // open, so the lock is what keeps them off the page's menus while a
        // message is being posted. Best effort: a meeting without captions is
        // named as before.
        await startCaptionEvidence(page, TEAMS_CAPTIONS, {
            ownNames: [details.lmaIdentity, details.scribeIdentity, details.scribeName, sanitizeTeamsDisplayName(details.scribeIdentity)],
            exclusive: (work) => this.chatLock.run(work),
            consent: meetingConsent,
        }).catch((e) => log.warn('[captions] could not start reading the captions (non-fatal):', e));

        await substep('In the meeting — opening chat panel…');
        log.info("Opening chat panel.");
        await this.chatLock.run(() => this.restoreChat(page));

        await substep('In the meeting — posting introduction message…');
        log.info("Sending introduction messages.");
        // The configured introduction, as on every other platform.
        await this.sendMessages(page, details.introMessages);
        // Right after the introduction, so the consent notice is posted as
        // soon as the VP is in (see TEAMS_CHAT_TURNED_OFF_SELECTOR).
        // The meeting consent flow, when the meeting runs one (meeting-consent.ts).
        // On the light-meetings client the chat shows each message's sender
        // (ChatCopyMerger), and the People pane gives the participant list and
        // its screenshot, under the safeguard in closePeoplePane. Elsewhere the
        // sender read from a row is not confirmed against a live meeting, so
        // senders count as hidden there and the People pane is not opened.
        const lightMeetings = isLightMeetingsUrl(page.url());
        let peopleClicked = false;
        attachMeetingConsent(page, {
            send: (messages) => this.sendMessages(page, messages),
            sendersHidden: !lightMeetings,
            chatTurnedOff: () => this.chatTurnedOff,
            readRoster: lightMeetings ? () => this.readPeopleRoster(page) : undefined,
            // Taken while no post is being typed, and a post waits for them.
            // The chat is brought on screen first the one way the VP does
            // (restoreChat: a no-op when it is open), and the reply the
            // screenshots are for scrolled into view where the pane renders it.
            screenshots: (focus) => this.chatLock.run(() => captureMeetingPanels(page, {
                showChat: () => this.restoreChat(page),
                showParticipants: async () => {
                    if (!lightMeetings || page.isClosed()) return false;
                    if (this.peopleGuard.disabled) {
                        log.info('[consent] no participant-list screenshot: the People pane is not opened again in this meeting.');
                        return false;
                    }
                    const opened = await this.openPeoplePane(page);
                    peopleClicked = opened !== 'no-button';
                    if (opened !== 'open') {
                        log.info(`[consent] no participant-list screenshot: ${opened === 'no-button' ? 'no People button found' : 'the People pane showed no list'}.`);
                        return false;
                    }
                    // The list the screenshot shows is the settled one, as for a
                    // reading. This holds the chat lock 4-10 s longer, so a post
                    // queued behind the evidence capture waits that much more.
                    this.notePeopleSettled(await readSettledPeopleTree(() => this.readPeopleRows(page)));
                    return true;
                },
                restore: async () => {
                    if (!peopleClicked) return;
                    peopleClicked = false;
                    await this.closePeoplePane(page);
                },
            }, focus)),
            leave: (objector) => {
                details.start = false;
                this.requestEnd({ reason: 'consent-objection', trigger: 'consent-objection', requestedBy: objector });
            },
        });

        await substep('In the meeting — listening for participants and transcript…');

        // Switch to speaker view — best-effort and SHORT-timed. This is a
        // cosmetic preference (better speaker attribution / video framing), not
        // required to be in the meeting and transcribe. The full-client ids
        // (#custom-view-button / #SpeakerView-button) don't exist in the
        // light-meetings anon client, so a hard waitForSelector here would block
        // the intro + transcription for up to waitingTimeout (5 min) or throw
        // and abort an otherwise-successful join. Try briefly, then move on.
        // On the anonymous light-meetings client the View panel opens in the
        // side rail in place of the chat, and that client offers no way to
        // bring the chat back (no chat button; its More menu has no Chat
        // item), so the VP would stop reading and posting the chat. There the
        // view is left as Teams sets it.
        if (/light-meetings/i.test(page.url())) {
            log.info('Speaker view not selected on the light-meetings client: its View panel would replace the chat.');
        } else {
        log.info("Opening view panel (best-effort).");
        try {
            const viewPanelElement = await page.waitForSelector("#custom-view-button", {
                timeout: 5000,
            });
            await viewPanelElement?.click({ timeout: POSITIONAL_CLICK_TIMEOUT_MS });
            log.info("Selecting speaker view.");
            const speakerViewElement = await page.waitForSelector("#SpeakerView-button", {
                timeout: 5000,
            });
            await speakerViewElement?.click({ timeout: POSITIONAL_CLICK_TIMEOUT_MS });
        } catch {
            log.info("View/speaker-view controls not found (likely light-meetings client) — skipping.");
        }
        }

        // All the in-meeting monitoring wiring below (attendee/speaker/message
        // observers) is set up AFTER we've marked JOINED. It's resilient
        // best-effort: a transient DOM/CDP error while installing any observer
        // must NOT abort an admitted VP (the crash latch in index.ts would flip
        // it to FAILED). Wrap the whole block; transcription start happens after
        // it regardless.
        try {
        // Attendee monitoring / auto-leave watchdog.
        //
        // The VP should leave once everyone else has gone, but the Teams
        // roster badge (span[data-tid="toolbar-item-badge"]) is a fragile
        // single signal: Teams hides/re-renders it during content-share,
        // full-screen, and gallery/speaker re-layouts, and a MutationObserver
        // callback can observe a transient empty text node. The previous
        // implementation fired the graceful-leave path on the FIRST reading
        // that parsed to <=1, so one transient DOM misread ended a live
        // meeting mid-sentence (GitHub #317, #318).
        //
        // Fix — mirror the debounced participants-watchdog already proven on
        // Zoom (see zoom.ts):
        //   - poll on a fixed interval instead of reacting to every mutation;
        //   - require pollsBeforeEnd *consecutive* genuine "<=1" reads
        //     (~60s grace) before leaving, so transient re-renders are absorbed;
        //   - corroborate a "badge missing/empty" reading against the in-meeting
        //     chrome, and when that chrome is present treat it as evidence of a
        //     live meeting rather than as a strike — on Teams the badge
        //     legitimately disappears mid-meeting, and because nothing here moves
        //     the pointer, an auto-hidden toolbar stays hidden for the whole of a
        //     share (GitHub #660);
        //   - only an uncorroborated miss counts, on its own wider bound
        //     (pollsBeforeEndMissing) — see decideAttendeeAction.
        // Audio silence is deliberately NOT a leave signal (long silent
        // document reviews are real meetings).
        const watchdogConfig = resolveAttendeeWatchdogConfig();
        log.info(
            'Listening for attendee changes ' +
                `(poll ${watchdogConfig.pollMs}ms, alone x${watchdogConfig.pollsBeforeEnd}, ` +
                `badge-missing-and-not-in-meeting x${watchdogConfig.pollsBeforeEndMissing}).`,
        );
        // Until somebody else has been counted, a lonely count does not end the
        // meeting before the first-attendee wait is over (first-attendee-wait.ts).
        const firstAttendee = new FirstAttendeeWait();
        let firstAttendeeWaitReported = false;
        const watchdogState: AttendeeWatchdogState = {
            consecutiveLonely: 0,
            consecutiveMissing: 0,
            suppressedMissing: 0,
            unreadableRun: 0,
        };
        // setInterval does not await an async callback, so a tick that outlasts
        // the cadence would overlap the next one and each overlapping tick would
        // increment the counters independently — making the wall-clock tolerance
        // shorter than the configured number of polls. Not reachable at the 20s
        // default, but three sequential page.evaluate round trips at the 1000ms
        // minimum on a loaded host is a different matter.
        let pollInFlight = false;
        // The previous poll read the badge itself; on light-meetings its loss is read from the People pane at once (peopleCountStep).
        let badgeReadLastPoll = false;
        // End-screen text must be seen on two consecutive polls; a post-meeting URL ends at once.
        const postMeetingScreen = new PostMeetingScreenConfirmation();
        const attendeeWatchdog = setInterval(async () => {
            if (page.isClosed()) {
                clearInterval(attendeeWatchdog);
                return;
            }
            if (pollInFlight) return;
            pollInFlight = true;
            try {

                // Strongest signal first: Teams' post-meeting screen ("You left the
                // meeting" / "The meeting has ended", or a /postmeeting-style URL).
                // Checking it before the roster badge means an ended meeting is
                // detected without waiting out the badge debounce (GitHub #540). A
                // URL ends the session in one poll; the screen's words, matched only
                // as a whole line or text node, must be seen on two consecutive polls
                // (PostMeetingScreenConfirmation), so a passing notification cannot
                // end it (#1126).
                let how: string | null = null;
                try {
                    const screen = await page.evaluate(teamsEndScreenTextInPage, {
                        excluded: TEAMS_END_SCREEN_EXCLUDED_SELECTORS,
                        maxChars: TEAMS_END_SCREEN_MAX_CHARS,
                        maxNodeChars: TEAMS_END_SCREEN_PHRASE_MAX_CHARS,
                        maxNodes: TEAMS_END_SCREEN_MAX_TEXT_NODES,
                    });
                    how = postMeetingScreenMatch(screen.url, screen.text, screen.nodes);
                } catch {
                    // Page closed/navigated or CDP error — fall through to the badge
                    // reading, which handles unknown state with its own debounce.
                    how = null;
                }

                const screenAction = postMeetingScreen.observe(how);
                if (screenAction === 'end') {
                    log.info(`Teams meeting has ended (${how}) — leaving.`);
                    clearInterval(attendeeWatchdog);
                    details.start = false;
                    this.requestEnd({ reason: 'host-ended', trigger: 'post-meeting-screen' });
                    return;
                }
                if (screenAction === 'confirming') {
                    log.info(`Teams end-of-meeting text seen (${how}); leaving if the next poll sees it too.`);
                }

                let reading: AttendeeReading;
                try {
                    reading = await page.evaluate(() => {
                        const badgeElement = document.querySelector('span[data-tid="toolbar-item-badge"]');
                        if (!badgeElement) return { state: 'BADGE_MISSING' as const };
                        const text = (badgeElement.textContent || '').trim();
                        if (text === '') return { state: 'BADGE_MISSING' as const };
                        const n = parseInt(text, 10);
                        return { state: 'OK' as const, count: Number.isFinite(n) ? n : 0 };
                    });
                } catch {
                    // page.evaluate threw — page closed/navigated or CDP error.
                    reading = { state: 'BADGE_MISSING' };
                }

                // An unreadable badge on its own says nothing: it is equally the
                // signature of a meeting that ended and of a toolbar that collapsed
                // during a share. isInMeeting() tests ~18 in-meeting signals — the
                // stage, the calling screen, the call controls — so it distinguishes
                // the two without depending on the toolbar being expanded or on the
                // client's UI language. Only a miss with NO in-meeting chrome behind
                // it is allowed to count toward leaving.
                // The light-meetings client has no badge; its People pane has the
                // count ("In this meeting (N)", the VP included), read at most once
                // a minute (readPeopleRoster).
                // Read once per poll, so the pane decision and the watchdog's agree.
                const participantsActive = participantsActiveWithin();
                const badgeWasRead = badgeReadLastPoll;
                badgeReadLastPoll = reading.state === 'OK';
                let countFrom = 'badge';
                if (reading.state === 'BADGE_MISSING') {
                    // The pane is opened for the watchdog when the badge has just
                    // gone, after two minutes without participant speech, and to
                    // re-check a count of one or fewer; otherwise the count last read
                    // is used if fresh (peopleCountStep).
                    const mayOpen = !participantsActiveWithin(PEOPLE_PANE_QUIET_MS);
                    const people = await this.peopleCountForWatchdog(page, mayOpen, badgeWasRead);
                    if (people === 'hold') {
                        // A count of one from the last real read, between reads:
                        // neither a new reading of it nor an unreadable poll, so this
                        // poll is not decided and "alone" is counted in pane reads.
                        return;
                    }
                    if (people !== null) {
                        reading = { state: 'OK', count: people };
                        countFrom = 'People pane';
                    }
                }

                let inMeetingVia: string | null = null;
                if (reading.state === 'BADGE_MISSING') {
                    inMeetingVia = await this.inMeetingSignal(page);
                    if (inMeetingVia !== null) reading = { state: 'BADGE_MISSING_IN_MEETING' };
                }

                const decision = decideAttendeeAction(reading, watchdogState, watchdogConfig, participantsActive);
                if (reading.state === 'OK') {
                    meetingConsent.noteAttendeeCount(reading.count);
                    firstAttendee.note(reading.count);
                    log.info(
                        `DEBUG: Teams attendee count (${countFrom}): ${reading.count}, ` +
                            `hasOthers: ${reading.count > 1}, ` +
                            `consecutiveLonely: ${watchdogState.consecutiveLonely}/${watchdogConfig.pollsBeforeEnd}`,
                    );
                } else if (participantsActive) {
                    const ago = Math.round((Date.now() - (lastParticipantActivity().at ?? Date.now())) / 1000);
                    log.info(
                        'DEBUG: Teams attendee count unreadable, but a participant was active ' +
                            `${ago} s ago (${lastParticipantActivity().source}) — the meeting is live; not counting toward leaving.`,
                    );
                } else if (reading.state === 'BADGE_MISSING_IN_MEETING') {
                    const spent = watchdogState.suppressedMissing > watchdogConfig.maxSuppressedPolls;
                    log.info(
                        'DEBUG: Teams attendee badge missing/empty but in-meeting chrome is present ' +
                            `(matched ${inMeetingVia}) — ` +
                            `${watchdogState.suppressedMissing}/${watchdogConfig.maxSuppressedPolls} ` +
                            (spent
                                ? 'vetoes used, allowance SPENT: counting this as a miss from now on'
                                : 'vetoes used, not counting toward leaving. Expected during a ' +
                                  'content share or with a collapsed toolbar.'),
                    );
                } else {
                    log.info(
                        'DEBUG: Teams attendee badge missing/empty AND no in-meeting chrome — ' +
                            `${watchdogState.consecutiveMissing}/${watchdogConfig.pollsBeforeEndMissing} consecutive ` +
                            '(the shape of a meeting that has ended; the post-meeting screen, when Teams ' +
                            'shows one, ends the meeting in a single poll instead)',
                    );
                }

                if (decision.action === 'end' && decision.reason === 'alone-in-meeting' && !firstAttendee.mayLeaveAlone()) {
                    if (!firstAttendeeWaitReported) {
                        firstAttendeeWaitReported = true;
                        log.info(
                            `Nobody else has joined yet (${decision.detail}) — waiting up to ` +
                                `${Math.round(firstAttendee.remainingMs() / 1000)} s more for the first attendee before leaving.`,
                        );
                    }
                } else if (decision.action === 'end') {
                    log.info(`LMA Virtual Participant is leaving: ${decision.detail}`);
                    clearInterval(attendeeWatchdog);
                    details.start = false;
                    this.requestEnd({ reason: decision.reason, trigger: decision.trigger });
                }
            } finally {
                pollInFlight = false;
            }
        }, watchdogConfig.pollMs);
        page.once('close', () => clearInterval(attendeeWatchdog));

        // Speaker attribution combines two signals:
        //   1) Page-side DOM MutationObserver — identifies human speakers via
        //      Teams' voice-level-stream-outline + vdi-frame-occlusion classes.
        //   2) AgentSpeakingDetector — emits started/stopped events based on
        //      RMS of the voice agent's PCM output on agent_output.monitor.
        //
        // When the detector says the agent is speaking we attribute to LMA;
        // otherwise we report the last human DOM speaker.

        let lastMeetingSpeaker: string | null = null;
        let lastReportedSpeaker: string | null = null;

        const reportSpeaker = async (speaker: string) => {
            if (!speaker || speaker === lastReportedSpeaker) return;
            lastReportedSpeaker = speaker;
            await transcriptionService.speakerChange(speaker);
        };

        await page.exposeFunction("speakerChange", async (speaker: string) => {
            if (!speaker) return;
            lastMeetingSpeaker = speaker;
            await reportSpeaker(speaker);
        });

        if (voiceAssistant.isEnabled()) {
            const onAgentStart = () => {
                reportSpeaker(details.scribeIdentity).catch(() => {});
            };
            const onAgentStop = () => {
                if (lastMeetingSpeaker) {
                    reportSpeaker(lastMeetingSpeaker).catch(() => {});
                }
            };
            agentSpeakingDetector.on('started', onAgentStart);
            agentSpeakingDetector.on('stopped', onAgentStop);
            if (agentSpeakingDetector.isSpeaking()) onAgentStart();

            page.once('close', () => {
                agentSpeakingDetector.off('started', onAgentStart);
                agentSpeakingDetector.off('stopped', onAgentStop);
            });
        }

        log.info("Listening for speaker changes.");

        await page.evaluate(() => {
            console.log('DEBUG: Setting up speaker detection for both normal and screen sharing modes...');
            
            const findCurrentSpeaker = () => {
                // Method 1: Look for active speaking indicator (voice-level-stream-outline with vdi-frame-occlusion class)
                const speakingIndicator = document.querySelector('[data-tid="voice-level-stream-outline"].vdi-frame-occlusion');
                if (speakingIndicator) {
                    console.log('DEBUG: Found active speaking indicator, looking for associated participant...');
                    
                    // Find the participant container that contains this speaking indicator
                    const participantContainer = speakingIndicator.closest('[data-tid]:not([data-tid*="wrapper"]):not([data-tid*="button"]):not([data-tid*="avatar"]):not([data-tid*="outline"])');
                    if (participantContainer) {
                        const name = participantContainer.getAttribute('data-tid');
                        if (name && name.length > 0 && !name.includes('LMA')) {
                            console.log(`DEBUG: Active speaking indicator mode - speaker: "${name}"`);
                            return name;
                        }
                    }
                    
                    // Alternative: look for the participant element that's a sibling or parent
                    const participantElement = speakingIndicator.parentElement?.querySelector('[data-tid]:not([data-tid*="wrapper"]):not([data-tid*="button"]):not([data-tid*="avatar"]):not([data-tid*="outline"])');
                    if (participantElement) {
                        const name = participantElement.getAttribute('data-tid');
                        if (name && name.length > 0 && !name.includes('LMA')) {
                            console.log(`DEBUG: Active speaking indicator (sibling) mode - speaker: "${name}"`);
                            return name;
                        }
                    }
                }
                
                // Method 2: Check for screen sharing scenario
                const screenShareElement = document.querySelector('[data-stream-type="ScreenSharing"]');
                if (screenShareElement) {
                    console.log('DEBUG: Screen sharing detected, looking for speaker in video participants...');
                    
                    // When screen sharing, look for video participants (not the screen sharer)
                    const videoParticipants = document.querySelectorAll('[data-stream-type="Video"][data-tid]:not([data-tid*="LMA"])');
                    console.log(`DEBUG: Found ${videoParticipants.length} video participants during screen share`);
                    
                    for (const participant of videoParticipants) {
                        const name = participant.getAttribute('data-tid');
                        if (name && name.length > 0) {
                            console.log(`DEBUG: Screen sharing mode - speaker: "${name}"`);
                            return name;
                        }
                    }
                }
                
                // No active speaking indicator and no screen share — return
                // empty so the caller leaves the current speaker unchanged.
                // Avoid returning any "first participant tile" fallback here,
                // which would emit meaningless data-tid values (e.g. the
                // meeting-branding wrapper) while the agent is talking.
                return '';
            };

            const targetNode = document.querySelector('[data-tid="modern-stage-wrapper"]');
            const config = { 
                childList: true,
                subtree: true,
                characterData: true,
                attributes: true,
                attributeFilter: ['data-tid', 'class', 'data-stream-type']
            };
            
            const callback = (mutationList: MutationRecord[]) => {
                console.log(`DEBUG: Stage mutation detected, checking for speaker...`);
                const currentSpeaker = findCurrentSpeaker();
                if (currentSpeaker) {
                    (window as any).speakerChange(currentSpeaker);
                }
            };
            
            const observer = new MutationObserver(callback);
            if (targetNode) {
                observer.observe(targetNode, config);
                console.log('DEBUG: MutationObserver set up on modern-stage-wrapper');
            }

            // Set initial speaker
            const initialSpeaker = findCurrentSpeaker();
            if (initialSpeaker) {
                (window as any).speakerChange(initialSpeaker);
            }
        });

        await new Promise((resolve) => setTimeout(resolve, 1000));
        log.info("Listening for message changes.");
        // Incoming-message reader. The chat list is a VIRTUALIZED Fluent UI list
        // (message-pane-list-runway/viewport), so rows are recycled rather than
        // cleanly "added" — a childList MutationObserver misses them, and the
        // exact v2 node shape (div[dir=auto][role=heading][aria-level=4]) does
        // not exist on the anon light-meetings client. So instead of observing
        // mutations we POLL the rendered chat rows every ~2s and diff a seen-set.
        // The AI selector resolver is a one-shot request/response and the wrong
        // tool to run per-message, so it's NOT used per poll; instead it's a
        // bounded fallback (below) that fires once if our heuristic extraction
        // comes up empty for a sustained window, to survive a future redesign.
        // Installed again by the chat watch (watchChat, below) if a reload of
        // the page removes it.
        const installChatReader = () => page.evaluate(() => {
            (window as any).__lmaSeenMessages = new Set<string>();
            // Extraction driven by the real anon DOM (confirmed via dump): each
            // message renders an author span [data-tid="message-author-name"]
            // and a body in a [role="heading"] / [id^="content-"] node. Scrape
            // every message-ish row and return any not-yet-seen text. Also
            // accepts an optional extra selector discovered by the AI fallback.
            (window as any).__lmaScrapeMessages = (
                extraSelector?: string,
            ): Array<{ text: string; id: string | null; author: string | null; time: string | null; links: string[] }> => {
                const seen: Set<string> = (window as any).__lmaSeenMessages;
                const out: Array<{ text: string; id: string | null; author: string | null; time: string | null; links: string[] }> = [];
                // The element a message renders in, and the id Teams gives it.
                // ASSUMPTION (verify live): the row carries data-mid, or the
                // body an id of the form content-<message id>; the debug line
                // meeting-chat.ts writes says whether an id was found.
                const ROW = '[data-mid], [data-tid="chat-pane-message"], [data-tid="chat-pane-item"], [role="listitem"]';
                const MESSAGE_SELECTORS = [
                    'div[dir="auto"][role="heading"][aria-level="4"]', // v2 client
                    '[data-tid="messageBodyContent"]',
                    '[data-tid="messageContent"]',
                    '[id^="content-message-body-"]',
                    '[id^="content-"][class*="Primitive"]',
                    '[data-tid="control-message-renderer"]',
                    '[role="heading"]',
                    '.ui-chat__messagecontent',
                ];
                if (extraSelector) MESSAGE_SELECTORS.unshift(extraSelector);
                const nodes = new Set<Element>();
                for (const sel of MESSAGE_SELECTORS) {
                    try {
                        document.querySelectorAll(sel).forEach((n) => nodes.add(n));
                    } catch {
                        /* bad selector from AI — ignore */
                    }
                }
                // Within one message row the selectors overlap (a heading inside
                // a message body), so only the outermost match in the row is
                // read. Matches outside any row are each read, as before.
                const all = Array.from(nodes);
                const rowOf = new Map(all.map((n) => [n, n.closest(ROW)]));
                for (const node of all) {
                    const ownRow = rowOf.get(node);
                    if (ownRow && all.some((other) => other !== node && rowOf.get(other) === ownRow && other.contains(node))) {
                        continue;
                    }
                    const t = (node.textContent || '').replace(/\s+/g, ' ').trim();
                    // Skip empties and the system "invited to the meeting" notices.
                    if (!t || t.length > 2000) continue;
                    if (/was invited to the meeting/i.test(t)) continue;
                    const row = ownRow;
                    const ownId = /^content-/.test(node.id) ? node.id.replace(/^content-(message-body-)?/, '') : '';
                    const id = row?.getAttribute('data-mid') || ownId || null;
                    // Keyed on the message, not its text, so the same words
                    // sent twice are read twice and an edited message is not
                    // read again. Text only when no id is found, as before.
                    const key = id ? `id:${id}` : `text:${t}`;
                    if (seen.has(key)) continue;
                    seen.add(key);
                    const author =
                        (row?.querySelector('[data-tid="message-author-name"]')?.textContent || '').replace(/\s+/g, ' ').trim() ||
                        null;
                    const time = row?.querySelector('time')?.getAttribute('datetime') || null;
                    const links = Array.from(node.querySelectorAll('a[href]'))
                        .map((a) => (a as HTMLAnchorElement).href)
                        .filter(Boolean);
                    out.push({ text: t, id, author, time, links });
                }
                return out;
            };
        });
        await installChatReader();

        // One-shot diagnostic dump of the chat-list DOM (confirms real selectors
        // in CloudWatch). Kept — cheap and behind a single call.
        await this.dumpChatListDom(page);

        // Node-side poll loop. Runs until the page closes; each tick scrapes new
        // messages and routes them through messageChange (which handles end /
        // pause / resume / transcript-capture). emptyStreak drives the bounded
        // AI fallback: if we keep finding the chat list but extract nothing for
        // ~30s while it clearly has content, ask the AI resolver ONCE for the
        // message-node selector and feed it into the scraper.
        let aiMessageSelector: string | undefined;
        let aiTried = false;
        let emptyStreak = 0;
        // The first read returns what the panel already held when the VP got
        // in; it is still read for commands, but not added to the transcript.
        let firstRead = true;
        const chatCopies = new ChatCopyMerger();
        const pollMessages = async (): Promise<void> => {
            if (page.isClosed()) return;
            // The People pane is open for a moment: what it shows is not chat.
            // Messages posted meanwhile are read once it has closed.
            if (this.peoplePaneOpen) {
                setTimeout(() => { void pollMessages(); }, 1000);
                return;
            }
            try {
                // One message of a body and the heading that repeats it with
                // its sender (ChatCopyMerger), on the light-meetings client only:
                // elsewhere a message ending in "by <its author>" is as typed.
                const scraped: ScrapedChatMessage[] = await page.evaluate((extra) => (window as any).__lmaScrapeMessages(extra), aiMessageSelector);
                const fresh = isLightMeetingsUrl(page.url()) ? chatCopies.merge(scraped) : scraped;
                const history = firstRead;
                firstRead = false;
                // The images and file cards of the messages, while "Capture chat
                // attachments" is on (chat-attachments.ts). Each message's
                // attachments are offered as a line of their own, beside the
                // line the message's text is added as.
                const attachmentChats: IncomingChat[] = [];
                if (captureChatAttachmentsSetting()) {
                    const attachmentRows = await page
                        .evaluate(readTeamsChatAttachmentsInPage, TEAMS_ATTACHMENT_SELECTORS)
                        .catch(() => []);
                    attachmentChats.push(...teamsAttachmentChats(attachmentRows, history, (src) => pageBlobFetcher(page, src)));
                }
                // An attachment Teams draws on a message already offered (a pasted
                // image still loading then) is added to that message's line.
                for (const chat of attachmentChats) meetingChat.offerLateAttachments(chat);
                if (fresh.length) {
                    emptyStreak = 0;
                    for (const { text, ...row } of fresh) {
                        await this.handleIncomingMessage(page, text, { ...row, history });
                    }
                } else if (!aiTried) {
                    // Nothing extracted this tick. If the chat list visibly has
                    // content but our selectors find nothing for ~15 ticks (~30s),
                    // try the AI resolver ONCE to discover the message-body node.
                    emptyStreak += 1;
                    if (emptyStreak >= 15 && isResolverEnabled()) {
                        aiTried = true;
                        try {
                            const res = await findElementWithFallback(
                                page,
                                [],
                                {
                                    intent: 'A single Microsoft Teams chat message body element in the in-meeting chat panel (the text a participant typed, e.g. a "LMA leave" command). NOT the compose box, NOT a system "was invited" notice.',
                                    platform: 'TEAMS',
                                    step: 'teams.chat.messageNode',
                                    useScreenshot: true,
                                },
                                { maxRetries: 1, delayMs: 200 },
                            );
                            if (res?.selector) {
                                aiMessageSelector = res.selector;
                                log.info(`[teams] AI discovered chat message selector: ${res.selector}`);
                            }
                        } catch (e) {
                            log.warn('[teams] AI message-selector discovery failed (non-fatal):', e);
                        }
                    }
                }
            } catch {
                /* page navigating / context gone — try again next tick */
            }
            if (!page.isClosed()) setTimeout(() => { void pollMessages(); }, 2000);
        };
        void pollMessages();

        // The reader above sees only the rows the chat pane renders, so once
        // the pane closes nothing is read and nothing can be posted. On the
        // anonymous client there is no way back to it from the toolbar (see
        // restoreChat), so the People pane is opened only under the safeguard
        // in closePeoplePane, and the chat watch clicks nothing: every TEAMS_CHAT_WATCH_MS it checks the pane and, when it
        // has been closed from the meeting, logs that once with a dump of the
        // side rail (the dump once per meeting); posts made meanwhile report
        // that they were not posted. A reader that a reload of the page
        // removed is installed again, with what the chat already shows marked
        // as read so old commands are not run again.
        let closedReported = false;
        let sideRailDumped = false;
        const watchChat = async (): Promise<void> => {
            if (page.isClosed() || this.meetingOver) return;
            // Teams usually turns the chat off after the notice has been
            // posted, so it is looked for here too, not only when a post fails.
            if (!this.chatTurnedOff && (await this.chatShownTurnedOff(page))) void meetingConsent.noteChatTurnedOff();
            try {
                // Skipped while a post or a screenshot holds the chat pane.
                await this.chatLock.runIfFree(async () => {
                    const readerInstalled = await page
                        .evaluate(() => typeof (window as any).__lmaScrapeMessages === 'function')
                        .catch(() => true);
                    const action = chatWatchAction({
                        paneOpen: await this.chatInputVisible(page),
                        readerInstalled,
                        closedReported,
                    });
                    if (action === 'reinstall-reader') {
                        await installChatReader();
                        const primed = await page
                            .evaluate((extra) => (window as any).__lmaScrapeMessages(extra).length, aiMessageSelector)
                            .catch(() => 0);
                        log.warn(`[teams-chat] the chat reader was gone from the page; installed it again (${primed} message(s) already shown marked as read).`);
                    } else if (action === 'report-closed') {
                        closedReported = true;
                        log.warn('[teams-chat] the chat pane is closed; chat messages are not read, and posts are reported as not posted, until it is open again. The VP does not reopen it.');
                        if (!sideRailDumped) {
                            sideRailDumped = true;
                            await this.dumpSideRail(page);
                        }
                    } else if (action === 'report-reopened') {
                        closedReported = false;
                        log.info('[teams-chat] the chat pane is open again.');
                    }
                }, undefined);
            } catch (e) {
                log.warn('[teams-chat] the chat check failed (non-fatal):', e);
            }
            if (!page.isClosed() && !this.meetingOver) setTimeout(() => { void watchChat(); }, TEAMS_CHAT_WATCH_MS);
        };
        setTimeout(() => { void watchChat(); }, TEAMS_CHAT_WATCH_MS);
        } catch (e) {
            // A monitoring-setup failure is non-fatal: the VP is admitted and
            // (below) transcribing. Speaker/attendee attribution may be degraded
            // but the meeting still works.
            log.warn('In-meeting monitoring setup failed (non-fatal — VP remains in meeting):', e);
        }

        // Start transcription if enabled (LMA behavior). This is the actual
        // point of the VP, so it runs regardless of any best-effort chat /
        // monitoring hiccups above.
        // The consent flow, attached above, may already have released capture,
        // which starts transcription and posts the start messages itself.
        if (details.start && !transcriptionService.transcribing) {
            log.info(details.startMessages[0]);
            await this.sendMessages(page, details.startMessages);
            transcriptionService.startTranscription();
        }

        log.info("Waiting for meeting end.");
        let exitInfo: ExitInfo = { reason: 'unknown' };
        try {
            // Race the in-process end signal (chat command, etc.) against
            // multiple Teams meeting-end UI indicators. Each UI branch maps
            // to a structured ExitInfo so the orchestrator can persist and
            // log a single canonical reason.
            const hangupHidden: Promise<ExitInfo> = this.watchHangupHidden(page, Date.now() + details.meetingTimeout);
            const rejoinAppeared: Promise<ExitInfo> = page
                .waitForSelector('button[data-tid="anon-meeting-end-screen-rejoin-button"]', { timeout: details.meetingTimeout })
                .then((): ExitInfo => ({ reason: 'host-ended', trigger: 'REJOIN_BUTTON_APPEARED' }));
            const urlBlank: Promise<ExitInfo> = page
                .waitForFunction(() => window.location.href === 'about:blank', undefined, { timeout: details.meetingTimeout })
                .then((): ExitInfo => ({ reason: 'page-closed', trigger: 'URL_CHANGE_BLANK' }));

            exitInfo = await Promise.race([this.endRequested, hangupHidden, rejoinAppeared, urlBlank]);
            this.meetingOver = true;
        } catch (error) {
            log.info(`DEBUG: Teams meeting timeout error: ${error instanceof Error ? error.message : String(error)}`);
            log.info("Meeting timed out.");
            exitInfo = { reason: 'meeting-timeout', trigger: 'meetingTimeout' };
        } finally {
            details.start = false;
        }
        log.info(`Meeting ended (reason=${exitInfo.reason} trigger=${exitInfo.trigger ?? 'n/a'}).`);
        return exitInfo;
    }
}
