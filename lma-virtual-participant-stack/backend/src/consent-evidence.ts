/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Screenshots kept as consent evidence: the meeting chat, with the notice and
 * the replies, and the participant list, taken when consent is granted and on
 * every objection.
 *
 * Taken from the meeting page with Playwright rather than from the X11 display
 * the key frames are grabbed from (keyframe-sampler.ts), so the image is the
 * meeting and nothing a live-view viewer has open over it. Stored as the key
 * frames are, in the recordings bucket, under the folder the meeting consent
 * resolver accepts: lma-consent-evidence/<CallId, posixified>/ (see
 * docs/meeting-consent.md), with the same posixify rule.
 *
 * Before the chat's screenshot the chat is opened where the handler can open
 * it, and the typed reply the image is for is scrolled into view where it can
 * be found, so the reply the image is checked for is on screen.
 *
 * Opening the participant list can hide the chat on platforms whose side panel
 * shows one at a time, so a handler that opens it also says how to put the
 * chat back; every step is best effort, and a failure only means fewer images.
 */
import type { Frame, Page } from 'playwright-core';
import { randomBytes } from 'crypto';
import { posixifyFilename } from './keyframe-sampler.js';
import { createLogger } from './logger.js';

/** Where a panel's buttons are: the page, or the frame the meeting client runs in (Webex). */
type PanelRoot = Page | Frame;

const log = createLogger('consent-evidence');

// The same variable, and default, as the meeting consent resolver's, which refuses evidence outside it.
export const CONSENT_EVIDENCE_PREFIX = process.env.CONSENT_EVIDENCE_PREFIX || 'lma-consent-evidence/';

/** What one screenshot shows; `caption` is one line of the meeting's live captions (caption-reader.ts shootLine). */
export type EvidenceView = 'chat' | 'participants' | 'meeting' | 'caption';

export interface EvidenceShot {
    view: EvidenceView;
    image: Buffer;
    capturedAt: string;
    /**
     * On the chat's screenshot taken for one typed reply: the reply's message
     * element as the page held it (outerHTML, at most MAX_REPLY_HTML_LENGTH
     * characters) and how it was found, or null when it was not found.
     */
    reply?: RevealedReply | null;
}

/** The message element a typed reply was found in, scrolled into view for its screenshot. */
export interface RevealedReply {
    /** The element's outerHTML, cut at MAX_REPLY_HTML_LENGTH characters. */
    html: string;
    /** Found by the platform's message id, by its text beside the sender's name, or by its text alone. */
    foundBy: 'message-id' | 'sender' | 'text';
}

/** The most of a reply's message element kept for its evidence. */
export const MAX_REPLY_HTML_LENGTH = 16_000;

/** How a handler shows its participant list for a screenshot and then restores the chat. */
export interface EvidencePanels {
    /**
     * Makes sure the chat is open before its screenshot, without closing it
     * when it is open already (the toolbar buttons are toggles); true when it
     * is on screen. Never throws. Absent where the chat is always shown, or
     * cannot be opened safely.
     */
    showChat?: () => Promise<boolean>;
    /** Where the chat's messages are, to scroll a reply into view: the page, or the meeting's frame (Webex). */
    chatRoot?: PanelRoot;
    /** Shows the participant list; true when it is on screen. */
    showParticipants?: () => Promise<boolean>;
    /** Puts the page back as the VP uses it, with the chat open. */
    restore?: () => Promise<void>;
    /** Whether the chat and the participant list are on screen together already (Chime). */
    bothVisible?: boolean;
}

/** What the screenshots are taken for. */
export interface EvidenceFocus {
    /** The words of the typed reply the screenshots are for, scrolled into view where they can be found. */
    replyText?: string;
    /** Who sent that reply, as the chat showed them: picks their message among replies with the same words. */
    replySender?: string | null;
    /** The platform's id of that message, where the chat's elements carry it: found first. */
    replyMessageId?: string | null;
    /**
     * One panel only: the chat (an image for one typed reply) or the
     * participant list (who was present, beside replies imaged one by one).
     */
    only?: 'chat' | 'participants';
}

/** How long a chat that was just opened is given to render before its screenshot. */
const CHAT_SETTLE_MS = 600;

/** The S3 key of one evidence image. Sorts in time order; unique per image. */
export function consentEvidenceKey(callId: string, capturedAtMs: number, view: EvidenceView, suffix = randomBytes(3).toString('hex')): string {
    const stamp = new Date(capturedAtMs).toISOString().replace(/[:.]/g, '-');
    return `${CONSENT_EVIDENCE_PREFIX}${posixifyFilename(callId)}/${stamp}-${view}-${suffix}.jpg`;
}

async function shoot(page: Page, view: EvidenceView): Promise<EvidenceShot | null> {
    try {
        const image = await page.screenshot({ type: 'jpeg', quality: 70, timeout: 10_000 });
        return { view, image, capturedAt: new Date().toISOString() };
    } catch (error) {
        log.warn(`[consent] could not take the ${view} screenshot: ${String(error)}`);
        return null;
    }
}

/**
 * Scrolls the latest element whose text contains `text` into view, so a reply
 * is on screen in the chat's screenshot. A chat that renders only the rows in
 * view may not have the reply at all, and then nothing is scrolled. Answers
 * whether one was found. Never throws.
 */
export async function revealText(root: PanelRoot, text: string): Promise<boolean> {
    const wanted = text.replace(/\s+/g, ' ').trim().slice(0, 200);
    if (!wanted) return false;
    try {
        return await root.evaluate((needle: string) => {
            const fold = (value: string | null) => (value || '').replace(/\s+/g, ' ').trim().toLowerCase();
            const sought = fold(needle);
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            // A reply is a short message; the notice LMA posts quotes the reply
            // phrases inside a long one, and can be posted again after the
            // reply. So the latest short match wins, and a long one is used
            // only when there is no short one.
            let short: Element | null = null;
            let long: Element | null = null;
            for (let node = walker.nextNode(); node; node = walker.nextNode()) {
                const text = fold(node.textContent);
                if (!node.parentElement || !text.includes(sought)) continue;
                if (text.length <= sought.length + 80) short = node.parentElement;
                else long = node.parentElement;
            }
            const last = short ?? long;
            if (!last) return false;
            last.scrollIntoView({ block: 'nearest', inline: 'nearest' });
            return true;
        }, wanted);
    } catch {
        return false;
    }
}

/** A text element holding a reply's words, and the text of it and its ancestors, nearest first. */
export interface ReplyCandidate {
    key: string;
    /** Folded text content of the element, its parent, and so on, up to six levels. */
    texts: string[];
}

const foldText = (value: string | null | undefined): string => (value || '').replace(/\s+/g, ' ').trim().toLowerCase();

const WORD_CHARACTER = /[\p{L}\p{N}]/u;

/** Whether `name` appears in `text` as whole words, not inside a longer word ("Bo" in "Bob"). */
export function containsWholeName(text: string, name: string): boolean {
    if (!name) return false;
    for (let at = text.indexOf(name); at >= 0; at = text.indexOf(name, at + 1)) {
        const before = at > 0 ? text[at - 1] : '';
        const after = text[at + name.length] ?? '';
        if (!WORD_CHARACTER.test(before) && !WORD_CHARACTER.test(after)) return true;
    }
    return false;
}

const occurrences = (text: string, part: string): number => {
    let count = 0;
    for (let at = text.indexOf(part); at >= 0 && part; at = text.indexOf(part, at + part.length)) count += 1;
    return count;
};

/**
 * How far out from a reply's text element its message is: the nearest
 * ancestor that also names the sender, as whole words. The walk stops at an
 * ancestor holding the reply's words more than once, which is the chat list
 * rather than one message, so another participant's identical reply never
 * stands in for this one. Without the sender, a fixed two levels out.
 */
export function messageLevel(texts: string[], needle: string, name: string): { level: number; named: boolean } {
    for (let level = 0; level < texts.length && level < 6; level += 1) {
        if (occurrences(texts[level], needle) > 1) break;
        if (name && containsWholeName(texts[level], name)) return { level, named: true };
    }
    return { level: Math.min(2, Math.max(0, texts.length - 1)), named: false };
}

/**
 * Which candidate is the reply sought: the latest one whose message names its
 * sender, else the latest with the words. Null when there is none.
 */
export function chooseReply(
    candidates: ReplyCandidate[],
    text: string,
    sender?: string | null,
): { key: string; level: number; foundBy: 'sender' | 'text' } | null {
    const needle = foldText(text);
    const name = foldText(sender);
    let bySender: { key: string; level: number } | null = null;
    let byText: { key: string; level: number } | null = null;
    for (const candidate of candidates) {
        const found = messageLevel(candidate.texts, needle, name);
        if (found.named) bySender = { key: candidate.key, level: found.level };
        byText = { key: candidate.key, level: found.level };
    }
    if (bySender) return { ...bySender, foundBy: 'sender' };
    if (byText) return { ...byText, foundBy: 'text' };
    return null;
}

/** The attribute that marks a reply's candidate elements between the two page calls. */
const CANDIDATE_ATTRIBUTE = 'data-lma-reply-candidate';

/**
 * Scrolls the message element of one typed reply into view, and answers it:
 * the element carrying the platform's message id when one is given and found;
 * else the message chooseReply picks among the short elements with the
 * reply's words, by the sender's name; else the latest with the words. Null
 * when nothing is found. Never throws.
 */
export async function revealReply(
    root: PanelRoot,
    text: string,
    sender?: string | null,
    messageId?: string | null,
): Promise<RevealedReply | null> {
    const wanted = text.replace(/\s+/g, ' ').trim().slice(0, 200);
    if (!wanted) return null;
    try {
        // 1. The element with the message id, or the candidates, marked.
        const first = await root.evaluate(
            ({ needle, id, max, mark }: { needle: string; id: string; max: number; mark: string }) => {
                const fold = (value: string | null) => (value || '').replace(/\s+/g, ' ').trim().toLowerCase();
                const sought = fold(needle);
                if (id) {
                    const quoted = id.replace(/["\\]/g, '\\$&');
                    for (const attr of ['data-message-id', 'data-mid', 'data-id', 'id']) {
                        const el = document.querySelector(`[${attr}="${quoted}"]`);
                        if (el) {
                            el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                            return { found: { html: (el.outerHTML || '').slice(0, max), foundBy: 'message-id' as const } };
                        }
                    }
                }
                const candidates: Array<{ key: string; texts: string[] }> = [];
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                for (let node = walker.nextNode(); node; node = walker.nextNode()) {
                    const value = fold(node.textContent);
                    const parent = node.parentElement;
                    if (!parent || !value.includes(sought) || value.length > sought.length + 80) continue;
                    const key = String(candidates.length);
                    parent.setAttribute(mark, key);
                    const texts: string[] = [];
                    for (let el: Element | null = parent, level = 0; el && level < 6; el = el.parentElement, level += 1) {
                        texts.push(fold(el.textContent));
                    }
                    candidates.push({ key, texts });
                }
                return { candidates };
            },
            { needle: wanted, id: messageId || '', max: MAX_REPLY_HTML_LENGTH, mark: CANDIDATE_ATTRIBUTE },
        );
        if ('found' in first && first.found) return first.found;
        const candidates = ('candidates' in first && first.candidates) || [];
        const choice = chooseReply(candidates, wanted, sender);
        // 2. The chosen message scrolled to and answered, every mark removed first.
        return await root.evaluate(
            ({ key, level, foundBy, max, mark }: { key: string; level: number; foundBy: string; max: number; mark: string }) => {
                let el: Element | null = key ? document.querySelector(`[${mark}="${key}"]`) : null;
                for (const marked of Array.from(document.querySelectorAll(`[${mark}]`))) marked.removeAttribute(mark);
                for (let up = 0; el && up < level && el.parentElement; up += 1) el = el.parentElement;
                if (!el) return null;
                el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                return { html: (el.outerHTML || '').slice(0, max), foundBy: foundBy as 'sender' | 'text' };
            },
            { key: choice?.key ?? '', level: choice?.level ?? 0, foundBy: choice?.foundBy ?? 'text', max: MAX_REPLY_HTML_LENGTH, mark: CANDIDATE_ATTRIBUTE },
        );
    } catch {
        return null;
    }
}

/**
 * Before the chat's screenshot: the chat opened if the handler can open it,
 * and the reply the screenshots are for scrolled into view. Best effort.
 */
async function prepareChat(page: Page, panels: EvidencePanels, focus: EvidenceFocus): Promise<RevealedReply | null> {
    if (panels.showChat) {
        try {
            const shown = await panels.showChat();
            if (!shown) log.info('[consent] the chat could not be opened for its evidence screenshot');
        } catch (error) {
            log.warn(`[consent] could not open the chat for its evidence screenshot: ${String(error)}`);
        }
    }
    let reply: RevealedReply | null = null;
    if (focus.replyText) {
        reply = await revealReply(panels.chatRoot ?? page, focus.replyText, focus.replySender, focus.replyMessageId);
        log.info(
            `[consent] the reply ${reply ? `was scrolled into view (found by ${reply.foundBy})` : 'was not found on the page'} for its evidence screenshot`,
        );
    }
    if (panels.showChat || focus.replyText) await new Promise((resolve) => setTimeout(resolve, CHAT_SETTLE_MS));
    return reply;
}

/**
 * The screenshots for one moment: the chat, opened first where the handler
 * can open it and with the reply they are for scrolled into view where it
 * can be found, then the participant list, then the chat restored. Never
 * throws.
 */
export async function captureMeetingPanels(
    page: Page,
    panels: EvidencePanels = {},
    focus: EvidenceFocus = {},
): Promise<EvidenceShot[]> {
    const shots: EvidenceShot[] = [];
    if (page.isClosed()) return shots;
    if (focus.only !== 'participants' || panels.bothVisible) {
        const reply = await prepareChat(page, panels, focus);
        const first = await shoot(page, panels.bothVisible ? 'meeting' : 'chat');
        if (first) shots.push(focus.replyText ? { ...first, reply } : first);
    }
    if (focus.only === 'chat' || panels.bothVisible || !panels.showParticipants) return shots;
    let shown = false;
    try {
        shown = await panels.showParticipants();
    } catch (error) {
        log.warn(`[consent] could not show the participant list: ${String(error)}`);
    }
    if (shown) {
        await new Promise((resolve) => setTimeout(resolve, 800));
        const list = await shoot(page, 'participants');
        if (list) shots.push(list);
    } else {
        log.info('[consent] the participant list was not found on screen; no participant-list screenshot taken');
    }
    try {
        await panels.restore?.();
    } catch (error) {
        log.warn(`[consent] could not restore the chat panel: ${String(error)}`);
    }
    return shots;
}

/**
 * Clicks the first element matching one of `selectors` that is visible, and
 * reports whether one was. For opening and closing side panels by their
 * toolbar buttons, without the AI resolver's retries: evidence is not worth
 * holding the chat up for.
 */
export async function clickFirstVisible(page: PanelRoot, selectors: string[]): Promise<boolean> {
    for (const selector of selectors) {
        try {
            const handle = await page.$(selector);
            if (handle && (await handle.isVisible())) {
                await handle.click({ timeout: 3000 });
                return true;
            }
        } catch {
            /* try the next selector */
        }
    }
    return false;
}

/** Whether any of `selectors` matches a visible element. */
export async function anyVisible(page: PanelRoot, selectors: string[]): Promise<boolean> {
    for (const selector of selectors) {
        try {
            const handle = await page.$(selector);
            if (handle && (await handle.isVisible())) return true;
        } catch {
            /* try the next selector */
        }
    }
    return false;
}

/**
 * Panels for a browser join whose participant list opens from a toolbar
 * button: open it (unless it is already open), and afterwards close it again
 * if it was opened here, then let the handler reopen its chat.
 */
export function toolbarPanels(
    page: PanelRoot,
    options: { listVisible: string[]; open: string[]; close: string[]; reopenChat?: () => Promise<unknown> },
): EvidencePanels {
    let openedHere = false;
    return {
        showParticipants: async () => {
            if (await anyVisible(page, options.listVisible)) return true;
            openedHere = await clickFirstVisible(page, options.open);
            if (!openedHere) return false;
            for (let i = 0; i < 10; i += 1) {
                if (await anyVisible(page, options.listVisible)) return true;
                await new Promise((resolve) => setTimeout(resolve, 300));
            }
            // Clicked, but no list appeared: no screenshot is labelled as one.
            // restore() still closes what the click may have opened.
            return false;
        },
        restore: async () => {
            if (openedHere) await clickFirstVisible(page, options.close);
            openedHere = false;
            if (options.reopenChat) await options.reopenChat();
        },
    };
}
