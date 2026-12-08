/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reading the participant list from the participants pane on the Zoom browser
 * join (zoom.ts), and from the Meeting SDK's attendee list on the Zoom SDK
 * join (zoom-sdk.ts), for the consent flow's "who is present" list
 * (consent-roster.ts).
 *
 * The design follows the Teams People pane reader (teams-people-pane.ts):
 * the pane is opened from the toolbar, read and closed at once, when the
 * consent flow asks for the list but at most once every
 * PEOPLE_READ_INTERVAL_MS (the last list answers in between), never while a
 * post or an evidence screenshot holds the chat (AsyncLock.runIfFree), and
 * never again in the meeting once the chat could not be brought back after it
 * closed (PeoplePaneGuard). When no list can be read the consent flow falls
 * back to the attendee count and the names it has seen, and the pane is tried
 * again a minute later.
 *
 * ONLY PARTLY SEEN IN A LIVE MEETING. Unlike the Teams pane, whose DOM was
 * measured in live meetings, the shapes below are assumptions about the Zoom
 * web client, written from the class names the evidence screenshots already
 * rely on and from the web client's published markup:
 *
 * - the pane is on screen when `.participants-section-container` or
 *   `.participants-ul` is (these two are used today for the evidence
 *   screenshots);
 * - its title is `.participants-header__title`, reading "Participants (N)",
 *   N counting the VP;
 * - each participant row holds the display name in
 *   `.participants-item__display-name` and its role badge, such as
 *   "(Host, me)", in `.participants-item__name-label`, both inside a
 *   `.participants-li` row;
 * - attendees waiting to be admitted, which a host's pane lists too, are
 *   inside an element whose class contains "waiting-room". In one live
 *   meeting (2026-12-08) the reader found every row, the VP's own included,
 *   marked so, and no title: a marker that also covers the VP's row is taken
 *   as a class around the whole list, not the waiting room
 *   (parseZoomParticipants), and the log names the marker's class;
 * - the list is virtualised: in a long meeting only the rows in view are
 *   drawn, so the rows read can be fewer than N. They are not scrolled; the
 *   seats no name accounts for stay unidentified (consent-roster.ts).
 *
 * A pane that does not match (no rows, a title in another form, more rows than
 * the title's count) gives no names, and is logged once by shape, never by
 * name.
 *
 * Nothing here imports Playwright: the in-page function is passed whole to
 * page.evaluate, and the rest takes its page actions as functions, so all of
 * it is unit-tested.
 */

import { normalizeParticipantName } from './consent-matcher.js';
import type { Logger } from './logger.js';
import { PEOPLE_READ_INTERVAL_MS, peopleCloseVerdict, PeoplePaneGuard } from './teams-people-pane.js';

export { PEOPLE_READ_INTERVAL_MS };

/** Selectors for the participants pane, all assumptions until measured live (see above). */
export const ZOOM_PARTICIPANTS_SELECTORS = {
    /** The pane is on screen when one of these is. */
    list: ['.participants-section-container', '.participants-ul'],
    /** The toolbar button while the pane is closed ("open the participants list pane"). */
    open: ['button[aria-label^="open the participants list pane" i]', 'button[aria-label*="participants" i][aria-label^="open" i]'],
    /** The same button while the pane is open. */
    close: ['button[aria-label^="close the participants list pane" i]', 'button[aria-label*="participants" i][aria-label^="close" i]'],
    /** The pane's title, "Participants (N)". */
    title: '.participants-header__title',
    /** A participant's display name. */
    name: '.participants-item__display-name',
    /** A participant's role badge, "(Host, me)". */
    label: '.participants-item__name-label',
    /** One participant's row. */
    item: '.participants-li',
    /** Around attendees waiting to be admitted. */
    waiting: '[class*="waiting-room"]',
} as const;

export type ZoomParticipantsSelectors = {
    list: readonly string[];
    title: string;
    name: string;
    label: string;
    item: string;
    waiting: string;
};

/** How long the pane is given to show its list after the button is clicked. */
export const ZOOM_PARTICIPANTS_WAIT_MS = 3000;

/** At most this many rows are read. */
export const ZOOM_PARTICIPANTS_MAX_ROWS = 500;

/** One participant row as the page script reads it. */
export interface ZoomParticipantRow {
    /** The display name element's text. */
    name: string;
    /** The role badge's text, '' when there is none. */
    label: string;
    /** The row is in the waiting room, not in the meeting. */
    waiting: boolean;
    /**
     * The class names of the element that marked the row as waiting, for the
     * log when a reading is refused (class names only, never text).
     */
    waitingClass?: string;
}

/** What the page script read. */
export interface ZoomParticipantsDom {
    /** The pane was on screen. */
    found: boolean;
    /** The title's text, null when no title element was found. */
    title: string | null;
    rows: ZoomParticipantRow[];
}

/**
 * Reads the participants pane, in the page (passed whole to page.evaluate, so
 * it uses nothing from outside). Reads only; never clicks or scrolls.
 */
export function readZoomParticipantsInPage(sel: ZoomParticipantsSelectors): ZoomParticipantsDom {
    let root: Element | null = null;
    for (const s of sel.list) {
        root = document.querySelector(s);
        if (root) break;
    }
    if (!root) return { found: false, title: null, rows: [] };
    const titleEl = root.querySelector(sel.title) ?? document.querySelector(sel.title);
    const rows: ZoomParticipantRow[] = [];
    const names = Array.from(root.querySelectorAll(sel.name)).slice(0, 500);
    for (const el of names) {
        const item = el.closest(sel.item) ?? el.parentElement;
        const labelEl = item ? item.querySelector(sel.label) : null;
        const waitingEl = el.closest(sel.waiting);
        rows.push({
            name: (el.textContent || '').slice(0, 200),
            label: (labelEl?.textContent || '').slice(0, 100),
            waiting: !!waitingEl,
            ...(waitingEl ? { waitingClass: (waitingEl.getAttribute('class') ?? '').slice(0, 120) } : {}),
        });
    }
    return { found: true, title: titleEl ? (titleEl.textContent || '').slice(0, 100) : null, rows };
}

/** The roles a badge can name; anything else in parentheses is part of the name. */
const ROLE_WORDS = new Set([
    'host',
    'co-host',
    'cohost',
    'me',
    'you',
    'guest',
    'participant',
    'attendee',
    'panelist',
    'interpreter',
    'sign language interpreter',
    'organizer',
    'external',
]);

const tidy = (text: string): string => text.replace(/\s+/g, ' ').trim();

/** The roles in a badge such as "(Host, me)"; empty when any part is not a role. */
function rolesOf(text: string): string[] {
    const inner = tidy(text).replace(/^\(/, '').replace(/\)$/, '');
    if (!inner) return [];
    const parts = inner.split(',').map((part) => part.trim().toLowerCase());
    return parts.every((part) => ROLE_WORDS.has(part)) ? parts : [];
}

/**
 * A display name with any role badges Zoom shows after it taken off
 * ("Ana Silva (Host, me)" is "Ana Silva", host and me), and the roles. A
 * parenthesis that is not a list of roles ("Bob (Sales)") stays in the name.
 */
export function stripZoomRoleBadges(text: string): { name: string; roles: string[] } {
    let name = tidy(text);
    const roles: string[] = [];
    for (;;) {
        const m = name.match(/\s*\(([^()]*)\)$/);
        if (!m) break;
        const found = rolesOf(m[1]);
        if (found.length === 0) break;
        roles.push(...found);
        name = name.slice(0, name.length - m[0].length).trim();
    }
    return { name, roles };
}

/** What one reading of the pane gave. */
export type ZoomParticipantsReading =
    | {
          ok: true;
          /** The title's count, VP included; null when the pane shows no title. */
          count: number | null;
          /** The other participants' display names. */
          names: string[];
          /** The rows read in the meeting, the VP's included. */
          rows: number;
      }
    /** The pane was not in the shape assumed; nothing in it is used. */
    | { ok: false; why: string };

const TITLE = /^Participants\s*\((\d{1,4})\)$/i;

/**
 * The participants in the meeting, with the VP left out (its row's badge says
 * "me", or its name is one of `ownNames`) and role badges taken off. Attendees
 * in the waiting room are not in the meeting and are not listed. A row with no
 * name gives no name, so the list is shorter than the count and the consent
 * roster lists that seat as unidentified.
 */
export function parseZoomParticipants(dom: ZoomParticipantsDom, ownNames: string[] = []): ZoomParticipantsReading {
    if (!dom.found) return { ok: false, why: 'no participants list on screen' };
    let count: number | null = null;
    if (dom.title !== null) {
        const m = tidy(dom.title).match(TITLE);
        if (!m) return { ok: false, why: 'a title other than "Participants (N)"' };
        count = Number(m[1]);
        if (count < 1) return { ok: false, why: 'a count below one' };
    }
    const own = new Set(ownNames.map(normalizeParticipantName).filter((name) => name.length > 0));
    const isOwnRow = (row: ZoomParticipantRow): boolean => {
        const { name, roles } = stripZoomRoleBadges(row.name);
        return roles.includes('me') || rolesOf(row.label).includes('me') || own.has(normalizeParticipantName(name));
    };
    // The VP reads the pane from inside the meeting, so its own row is never in
    // the waiting room. When the element that marks a row as waiting is the one
    // that also marks the VP's row, it is a class on something around the whole
    // list rather than the waiting room, and rows it marks are not taken as
    // waiting; a row marked by another, nearer, waiting-room element still is.
    const ownMarker = dom.rows.find((row) => row.waiting && isOwnRow(row))?.waitingClass;
    const isWaiting = (row: ZoomParticipantRow): boolean =>
        row.waiting && !(ownMarker !== undefined && row.waitingClass === ownMarker);
    const inMeeting = dom.rows.filter((row) => !isWaiting(row));
    if (inMeeting.length === 0) return { ok: false, why: 'no participant rows' };
    if (count !== null && inMeeting.length > count) return { ok: false, why: 'more rows than the title counts' };
    const seen = new Set<string>();
    const names: string[] = [];
    for (const row of inMeeting) {
        const { name, roles } = stripZoomRoleBadges(row.name);
        const badge = rolesOf(row.label);
        if (roles.includes('me') || badge.includes('me')) continue;
        const display = name.slice(0, 100);
        const key = normalizeParticipantName(display);
        if (!key || own.has(key) || seen.has(key)) continue;
        seen.add(key);
        names.push(display);
    }
    return { ok: true, count, names, rows: inMeeting.length };
}

/** One attendee as the Meeting SDK's getAttendeeslist gives it (fields read defensively). */
export interface ZoomSdkAttendee {
    userId?: unknown;
    userName?: unknown;
    displayName?: unknown;
    isHold?: unknown;
}

/**
 * The other attendees' display names from the Meeting SDK's attendee list
 * (zoom-sdk-server.ts, __lmaAttendees), or null when there is no list. The
 * SDK puts the current user first; it is left out by its id, and by name as
 * well. Attendees on hold (in the waiting room) are not in the meeting. The
 * field names follow the SDK's typings and have not been checked against a
 * live meeting.
 */
export function zoomSdkAttendeeNames(list: unknown, selfUserId: unknown, ownNames: string[] = []): string[] | null {
    if (!Array.isArray(list) || list.length === 0) return null;
    const self = selfUserId === undefined || selfUserId === null || selfUserId === '' ? null : String(selfUserId);
    const own = new Set(ownNames.map(normalizeParticipantName).filter((name) => name.length > 0));
    const seen = new Set<string>();
    const names: string[] = [];
    for (const raw of list.slice(0, ZOOM_PARTICIPANTS_MAX_ROWS) as ZoomSdkAttendee[]) {
        if (!raw || typeof raw !== 'object') continue;
        if (self !== null && raw.userId !== undefined && raw.userId !== null && String(raw.userId) === self) continue;
        if (raw.isHold === true) continue;
        const text = typeof raw.userName === 'string' ? raw.userName : typeof raw.displayName === 'string' ? raw.displayName : '';
        const display = tidy(text).slice(0, 100);
        const key = normalizeParticipantName(display);
        if (!key || own.has(key) || seen.has(key)) continue;
        seen.add(key);
        names.push(display);
    }
    return names;
}

/** The page actions the reader takes, each of which never throws. */
export interface ZoomParticipantsPaneIo {
    /** The pane's list is on screen. */
    listVisible(): Promise<boolean>;
    /** Clicks the toolbar's open button; whether one was clicked. */
    clickOpen(): Promise<boolean>;
    /** Clicks the toolbar's close button; whether one was clicked. */
    clickClose(): Promise<boolean>;
    /** Runs readZoomParticipantsInPage; null when the page could not be read. */
    read(): Promise<ZoomParticipantsDom | null>;
    /** The chat compose box is on screen. */
    chatVisible(): Promise<boolean>;
    /** Opens the chat panel the one way the VP does (a no-op when it is open); whether the compose box is on screen after. */
    openChat(): Promise<boolean>;
    /** Whether the meeting is still on (false once the page is closed or the meeting has ended). */
    active(): boolean;
    /** The VP's own display names, left out of the list. */
    ownNames(): string[];
}

/** The lock the posts and the evidence screenshots hold (AsyncLock in teams-chat-pane.ts). */
export interface ChatLockLike {
    runIfFree<T, B>(fn: () => Promise<T>, whenBusy: B): Promise<T | B>;
}

type PaneLog = Pick<Logger, 'info' | 'warn' | 'always'>;

const pause = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * The participants pane on the Zoom browser join: read for the consent flow,
 * and shown for the consent evidence screenshot, both through openPane and
 * closePane so the same safeguard applies to both.
 */
export class ZoomParticipantsPane {
    /** When the pane may be opened, and whether it may be at all. */
    readonly guard: PeoplePaneGuard;

    /** The pane is open for a reading or a screenshot; the chat panel keeper stands aside meanwhile. */
    paneOpen = false;

    private shapeReported = false;

    private readonly wait: (ms: number) => Promise<void>;

    private readonly waitMs: number;

    constructor(
        private readonly io: ZoomParticipantsPaneIo,
        private readonly lock: ChatLockLike,
        private readonly log: PaneLog,
        options: { clock?: () => number; wait?: (ms: number) => Promise<void>; waitMs?: number } = {},
    ) {
        this.guard = new PeoplePaneGuard(options.clock ?? Date.now);
        this.wait = options.wait ?? pause;
        this.waitMs = options.waitMs ?? ZOOM_PARTICIPANTS_WAIT_MS;
    }

    /**
     * Opens the pane unless it is on screen already. 'open' when its list is
     * on screen; 'no-list' when the button was clicked but no list showed
     * within the wait (the caller still closes what the click may have
     * opened); 'no-button' when nothing was clicked. `openedHere` says whether
     * this call opened it, and so whether closePane should close it.
     */
    async openPane(): Promise<{ state: 'open' | 'no-list' | 'no-button'; openedHere: boolean }> {
        this.paneOpen = true;
        if (await this.io.listVisible()) return { state: 'open', openedHere: false };
        if (!(await this.io.clickOpen())) {
            this.paneOpen = false;
            return { state: 'no-button', openedHere: false };
        }
        for (let waited = 0; waited < this.waitMs; waited += 250) {
            if (await this.io.listVisible()) return { state: 'open', openedHere: true };
            await this.wait(250);
        }
        return { state: (await this.io.listVisible()) ? 'open' : 'no-list', openedHere: true };
    }

    /**
     * Closes the pane when this VP opened it, then makes sure the chat
     * compose box is on screen: when it is not, opens the chat once; when the
     * chat was on screen before the pane opened and cannot be brought back,
     * the pane is not opened again in this meeting. Never throws.
     */
    async closePane(openedHere: boolean, chatWasVisible: boolean): Promise<void> {
        try {
            if (openedHere && (await this.io.listVisible())) {
                await this.io.clickClose();
                for (let i = 0; i < 8 && (await this.io.listVisible()); i += 1) await this.wait(250);
            }
            const check = async () => ({ composeVisible: await this.io.chatVisible(), chatTurnedOff: false });
            let verdict = peopleCloseVerdict(await check(), false);
            if (verdict !== 'recover') return;
            if (chatWasVisible) {
                this.log.warn('[zoom-participants] the chat compose box is not on screen after the participants pane was closed; opening the chat once.');
            }
            await this.io.openChat();
            verdict = peopleCloseVerdict(await check(), true);
            if (verdict === 'chat-open') {
                if (chatWasVisible) this.log.always('[zoom-participants] the chat compose box is back after the participants pane was closed.');
                return;
            }
            // A chat that was not on screen before (Zoom closes it during a
            // screen share) is the chat panel keeper's to reopen; only a chat
            // the pane took away stops the pane being opened again.
            if (!chatWasVisible) return;
            this.guard.disable();
            this.log.always(
                '[zoom-participants] the chat compose box did not come back after the participants pane was closed; ' +
                    'the participants pane is not opened again in this meeting, so the participant list falls back to the attendee count and the names seen.',
            );
        } catch (e) {
            this.log.warn('[zoom-participants] closing the participants pane failed (non-fatal):', e);
        } finally {
            this.paneOpen = false;
        }
    }

    /**
     * The participant list for the consent flow (readRoster in
     * consent-runtime.ts): the pane opened, read and closed at once, at most
     * once every PEOPLE_READ_INTERVAL_MS (the last list answers in between),
     * only while no post or screenshot holds the chat, and never once the
     * guard is disabled. Null, and the flow falls back to the attendee count
     * and the names it has seen, when no list could be read.
     */
    async readRoster(): Promise<string[] | null> {
        if (!this.io.active()) return null;
        const step = this.guard.next();
        if (step === 'off') return null;
        if (step === 'cached') return this.guard.cached;
        return this.lock.runIfFree(async () => {
            const chatWasVisible = await this.io.chatVisible();
            let opened: Awaited<ReturnType<ZoomParticipantsPane['openPane']>> = { state: 'no-button', openedHere: false };
            let dom: ZoomParticipantsDom | null = null;
            try {
                opened = await this.openPane();
                if (opened.state === 'open') dom = await this.io.read();
            } catch {
                dom = null;
            } finally {
                if (opened.state !== 'no-button' || this.paneOpen) await this.closePane(opened.openedHere, chatWasVisible);
            }
            const reading = dom ? parseZoomParticipants(dom, this.io.ownNames()) : null;
            if (reading && !reading.ok && !this.shapeReported) {
                this.shapeReported = true;
                const rows = dom?.rows.length ?? 0;
                const title = (dom?.title ?? '').replace(/[^\p{L}\s()]/gu, '').trim().slice(0, 40);
                const waiting = dom?.rows.filter((row) => row.waiting).length ?? 0;
                const markers = [...new Set((dom?.rows ?? []).map((row) => row.waitingClass).filter(Boolean))].join(' | ');
                this.log.always(
                    `[zoom-participants] the participants pane is not in the shape this VP reads (${reading.why}; ${rows} row(s), ${waiting} marked waiting${markers ? ` by class "${markers}"` : ''}; title: ${title || 'none'}); its names are not used.`,
                );
            }
            const names = reading?.ok ? reading.names : null;
            this.guard.noteRead(names);
            if (this.guard.disabled) return null;
            if (reading?.ok) {
                const marked = dom?.rows.filter((row) => row.waiting).length ?? 0;
                const markers = [...new Set((dom?.rows ?? []).map((row) => row.waitingClass).filter(Boolean))].join(' | ');
                this.log.info(
                    `[zoom-participants] participants pane read: ${reading.rows} row(s) drawn` +
                        `${marked ? ` (${marked} marked waiting by class "${markers}")` : ''}` +
                        `${reading.count === null ? '' : ` of ${reading.count} in the meeting, the VP included`}; ${reading.names.length} other name(s).`,
                );
            } else {
                const why = reading
                    ? reading.why
                    : opened.state === 'no-button'
                      ? 'no participants button'
                      : opened.state === 'no-list'
                        ? `no list within ${this.waitMs / 1000} s`
                        : 'list not readable';
                this.log.info(`[zoom-participants] no participant list read from the participants pane (${why}).`);
            }
            return names;
        }, this.guard.cached);
    }
}
