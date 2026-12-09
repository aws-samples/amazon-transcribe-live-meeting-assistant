/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * What each meeting platform's live captions look like, for caption-reader.ts.
 *
 * The page is read in two halves. In the page, `snapshotCaptionsInPage` copies
 * the caption area into a plain tree (CaptionNode): tags, a few attributes and
 * text, in document order, each element with a number that stays the same for
 * as long as the element is on the page. In Node, each platform's `parse` finds
 * the caption lines in that tree: who is speaking and what they said. Keeping
 * the platform knowledge on the Node side is what lets it be tested on synthetic
 * markup (caption-platforms.test.ts), and lets a change of markup be fixed
 * without touching what runs in the page.
 *
 * Supported: Google Meet and the Microsoft Teams browser join. Not yet:
 *  - Zoom (web client). TODO: its live captions overlay shows the text without
 *    the speaker's name; the name is in the separate full-transcript panel, whose
 *    markup has not been examined. Needs a reading of that panel before it can be
 *    trusted to name anybody.
 *  - Webex. TODO: its captions markup has not been examined in a live meeting.
 *  - Chime, the Teams join through Azure Communication Services and the Zoom
 *    Meeting SDK join have no caption area on the page the VP reads.
 * A platform without a definition here reads no captions, and its rows are named
 * exactly as before.
 *
 * Every selector below is an ASSUMPTION modelled on the platforms' markup as
 * published for their web clients, not yet confirmed in a live meeting by this
 * project; the live check listed under "What has not been measured" in
 * docs/virtual-participant.md#naming-voices-from-the-meetings-captions, and the
 * caption check in integ-tests/test_meet_end_to_end.py, are what confirm them.
 * Each parser has a structural fallback for when the class names change.
 */
import type { Page } from 'playwright-core';
import { cleanMeetParticipantName } from './google-meet-page.js';

/** The caption area as `snapshotCaptionsInPage` copies it. A text node has tag `#text` and id 0. */
export interface CaptionNode {
    id: number;
    tag: string;
    attrs: Record<string, string>;
    text: string;
    children: CaptionNode[];
}

/** One caption line found in a snapshot. */
export interface CaptionEntry {
    /** The element's number, stable while the element is on the page. */
    elementId: number;
    speaker: string;
    text: string;
}

export type CaptionPlatformName = 'google-meet' | 'teams';

/** How an attempt to turn captions on ended. */
export type CaptionTurnOn = 'on' | 'already-on' | 'unavailable' | 'failed';

/** A platform's captions, for caption-reader.ts. */
export interface CaptionPlatform {
    readonly name: CaptionPlatformName;
    /** Where the caption area is, most specific first. */
    readonly rootSelectors: readonly string[];
    /** Hides the caption area from the picture (recording, key frames, screenshots, live view) without stopping it. */
    readonly hideCss: string;
    /** The caption lines in a snapshot of the caption area. */
    parse(root: CaptionNode): CaptionEntry[];
    /** A speaker name as the platform shows it, cleaned; null when it is not a name. */
    cleanName(raw: string): string | null;
    /** Turns the captions on for the VP. Never throws. `attempt` counts from 1. */
    turnOn(page: Page, attempt: number): Promise<CaptionTurnOn>;
}

// ─── Reading the page ────────────────────────────────────────────────────────

/** The attributes copied into a snapshot. */
export const CAPTION_SNAPSHOT_ATTRIBUTES = ['class', 'data-tid', 'aria-label', 'role', 'jsname', 'aria-checked'] as const;

export interface CaptionSnapshotArgs {
    roots: readonly string[];
    attributes: readonly string[];
    maxNodes: number;
    maxText: number;
}

/**
 * Runs IN THE PAGE (page.evaluate): self-contained, no imports. Copies the first
 * caption area found into a CaptionNode tree, or returns null when there is
 * none. Each element gets a number the first time it is seen, kept in a
 * WeakMap, and the element is kept by WeakRef under that number, so the reader
 * can later ask where a given line is on screen (`captionBoxInPage`).
 */
export function snapshotCaptionsInPage(args: CaptionSnapshotArgs): CaptionNode | null {
    const w = window as unknown as {
        __lmaCaptionIds?: WeakMap<Element, number>;
        __lmaCaptionEls?: Map<number, WeakRef<Element>>;
        __lmaCaptionNext?: number;
    };
    const ids = (w.__lmaCaptionIds ??= new WeakMap<Element, number>());
    const els = (w.__lmaCaptionEls ??= new Map<number, WeakRef<Element>>());
    let root: Element | null = null;
    for (const selector of args.roots) {
        try {
            root = document.querySelector(selector);
        } catch {
            root = null;
        }
        if (root) break;
    }
    if (!root) return null;
    if (els.size > 4000) {
        for (const [key, ref] of els) if (!ref.deref()) els.delete(key);
    }
    let count = 0;
    const walk = (el: Element): CaptionNode | null => {
        if (count >= args.maxNodes) return null;
        count += 1;
        let id = ids.get(el);
        if (id === undefined) {
            id = (w.__lmaCaptionNext ?? 0) + 1;
            w.__lmaCaptionNext = id;
            ids.set(el, id);
            els.set(id, new WeakRef(el));
        }
        const attrs: Record<string, string> = {};
        for (const name of args.attributes) {
            const value = el.getAttribute(name);
            if (value !== null) attrs[name] = value.slice(0, 200);
        }
        const children: CaptionNode[] = [];
        for (const child of Array.from(el.childNodes)) {
            if (child.nodeType === 3) {
                const text = (child.textContent ?? '').replace(/\s+/g, ' ');
                if (text.trim()) children.push({ id: 0, tag: '#text', attrs: {}, text: text.slice(0, args.maxText), children: [] });
            } else if (child.nodeType === 1) {
                const node = walk(child as Element);
                if (node) children.push(node);
            }
        }
        return { id, tag: el.tagName.toLowerCase(), attrs, text: '', children };
    };
    return walk(root);
}

/** Runs IN THE PAGE: where a snapshot element is on screen, or null when it is gone. */
export function captionBoxInPage(id: number): { x: number; y: number; width: number; height: number } | null {
    const w = window as unknown as { __lmaCaptionEls?: Map<number, WeakRef<Element>> };
    const el = w.__lmaCaptionEls?.get(id)?.deref();
    if (!el || !el.isConnected) return null;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 ? { x: r.x, y: r.y, width: r.width, height: r.height } : null;
}

/** A rectangle on the page, in CSS pixels from the viewport's top left. */
export interface CaptionBox {
    x: number;
    y: number;
    width: number;
    height: number;
}

export interface CaptionReplyBoxArgs {
    /** The line's element number (snapshotCaptionsInPage). */
    id: number;
    /** The words of the line to show, as the line's text has them (spacing and case ignored). */
    needle: string;
    /** The speaker's name as the line shows it. */
    name: string;
    /** Pixels added around the words and the name. */
    pad: number;
}

/**
 * Runs IN THE PAGE: where, in one caption line, the speaker's name and the
 * latest occurrence of `needle` are, as one rectangle to take a picture of
 * (`clip`), and every other piece of the line's text inside that rectangle, to
 * black out (`masks`): the speaker's earlier or later words in the same line.
 * Null when the line is gone or the words are not in it. Self-contained.
 */
export function captionReplyBoxInPage(args: CaptionReplyBoxArgs): { clip: CaptionBox; masks: CaptionBox[] } | null {
    const w = window as unknown as { __lmaCaptionEls?: Map<number, WeakRef<Element>> };
    const el = w.__lmaCaptionEls?.get(args.id)?.deref();
    if (!el || !el.isConnected) return null;
    const fold = (text: string): string => text.replace(/\s+/g, ' ').trim().toLowerCase();
    const nodes: Text[] = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if ((node.textContent ?? '').trim()) nodes.push(node as Text);
    }
    if (nodes.length === 0) return null;
    // The speaker's name: the text node that is the name, or else the first
    // short one that holds it (a platform may decorate it, "Dana Ruiz (Guest)").
    const wantedName = fold(args.name);
    const nameNode =
        nodes.find((node) => fold(node.data) === wantedName) ??
        nodes.find((node) => wantedName.length > 0 && fold(node.data).includes(wantedName) && fold(node.data).length <= wantedName.length + 20) ??
        null;
    // The line's other text, flattened with one space for each run of spacing,
    // remembering where each character came from.
    let flat = '';
    const at: Array<{ node: Text; offset: number }> = [];
    let space = true;
    for (const node of nodes) {
        if (node === nameNode) continue;
        for (let i = 0; i < node.data.length; i += 1) {
            const c = node.data[i];
            if (/\s/.test(c)) {
                if (!space) {
                    flat += ' ';
                    at.push({ node, offset: i });
                    space = true;
                }
            } else {
                flat += c.toLowerCase();
                at.push({ node, offset: i });
                space = false;
            }
        }
        if (!space) {
            flat += ' ';
            at.push({ node, offset: node.data.length });
            space = true;
        }
    }
    const needle = fold(args.needle);
    const start = needle ? flat.lastIndexOf(needle) : -1;
    if (start < 0) return null;
    const end = start + needle.length;
    const rectsOf = (from: { node: Text; offset: number }, to: { node: Text; offset: number }): DOMRect[] => {
        const range = document.createRange();
        range.setStart(from.node, from.offset);
        range.setEnd(to.node, Math.min(to.offset, to.node.data.length));
        return Array.from(range.getClientRects()).filter((r) => r.width > 0 && r.height > 0);
    };
    const last = at[end - 1];
    const words = rectsOf(at[start], { node: last.node, offset: last.offset + 1 });
    if (words.length === 0) return null;
    const shown = [...words];
    if (nameNode) {
        const range = document.createRange();
        range.selectNodeContents(nameNode);
        shown.push(...Array.from(range.getClientRects()).filter((r) => r.width > 0 && r.height > 0));
    }
    const left = Math.max(0, Math.min(...shown.map((r) => r.left)) - args.pad);
    const top = Math.max(0, Math.min(...shown.map((r) => r.top)) - args.pad);
    const right = Math.min(window.innerWidth, Math.max(...shown.map((r) => r.right)) + args.pad);
    const bottom = Math.min(window.innerHeight, Math.max(...shown.map((r) => r.bottom)) + args.pad);
    if (right <= left || bottom <= top) return null;
    const clip = { x: left, y: top, width: right - left, height: bottom - top };
    // Everything of the line's text before and after the words.
    const others: DOMRect[] = [];
    if (start > 0) others.push(...rectsOf(at[0], at[start]));
    if (end < at.length) {
        const tail = at[at.length - 1];
        others.push(...rectsOf(at[end], { node: tail.node, offset: tail.offset + 1 }));
    }
    const masks = others
        .filter((r) => r.right > left && r.left < right && r.bottom > top && r.top < bottom)
        .map((r) => ({ x: r.left - 1, y: r.top - 1, width: r.width + 2, height: r.height + 2 }));
    return { clip, masks };
}

/**
 * Runs IN THE PAGE: shows one caption line (`show` true), and nothing else of
 * the caption area, while the captions stay hidden by the platform's
 * `hideCss`: the area is made opaque but invisible, and only the marked line is
 * visible again (visibility, unlike opacity, can be given back to a
 * descendant). `show` false takes the mark and the style away. Self-contained.
 */
export function captionLineShownInPage(args: { id: number; roots: readonly string[]; styleId: string; show: boolean }): boolean {
    const mark = 'data-lma-caption-shot';
    document.getElementById(args.styleId)?.remove();
    for (const el of Array.from(document.querySelectorAll(`[${mark}]`))) el.removeAttribute(mark);
    if (!args.show) return true;
    const w = window as unknown as { __lmaCaptionEls?: Map<number, WeakRef<Element>> };
    const el = w.__lmaCaptionEls?.get(args.id)?.deref();
    if (!el || !el.isConnected) return false;
    el.setAttribute(mark, '1');
    const style = document.createElement('style');
    style.id = args.styleId;
    style.textContent =
        `${args.roots.join(', ')} { opacity: 1 !important; visibility: hidden !important; } ` +
        `[${mark}="1"], [${mark}="1"] * { visibility: visible !important; }`;
    // After the hiding style, so its opacity gives way to this one.
    (document.head || document.documentElement).appendChild(style);
    return true;
}

/** Runs IN THE PAGE: black boxes over `masks` (`hide` false removes them). Self-contained. */
export function captionMasksInPage(args: { id: string; masks: CaptionBox[]; hide: boolean }): void {
    document.getElementById(args.id)?.remove();
    if (!args.hide || args.masks.length === 0) return;
    const layer = document.createElement('div');
    layer.id = args.id;
    layer.style.cssText = 'position:fixed;left:0;top:0;width:0;height:0;z-index:2147483647;pointer-events:none;';
    for (const box of args.masks) {
        const mask = document.createElement('div');
        mask.style.cssText =
            `position:fixed;left:${box.x}px;top:${box.y}px;width:${box.width}px;height:${box.height}px;` + 'background:#000;';
        layer.appendChild(mask);
    }
    (document.body || document.documentElement).appendChild(layer);
}

// ─── Tree helpers ────────────────────────────────────────────────────────────

const classesOf = (node: CaptionNode): string[] => (node.attrs.class ?? '').split(/\s+/).filter(Boolean);
const hasClass = (node: CaptionNode, names: readonly string[]): boolean => classesOf(node).some((c) => names.includes(c));

/** Whether a subtree is a control (a button), whose text is a label rather than a caption. */
const isControl = (node: CaptionNode): boolean => node.tag === 'button' || node.attrs.role === 'button';

/** A Material icon ligature ("arrow_downward"), which is the text of an icon, not of a caption. */
const ICON_LIGATURE = /^[a-z0-9]+(?:_[a-z0-9]+)+$/;

/** A subtree's text in document order, without controls and icon ligatures. */
export function captionText(node: CaptionNode): string {
    if (node.tag === '#text') {
        const text = node.text.trim();
        return ICON_LIGATURE.test(text) ? '' : node.text;
    }
    if (isControl(node)) return '';
    return node.children.map(captionText).join('');
}

const tidy = (text: string): string => text.replace(/\s+/g, ' ').trim();

/** Every node of a tree, parents before children. */
function* nodesOf(node: CaptionNode): Generator<CaptionNode> {
    yield node;
    for (const child of node.children) yield* nodesOf(child);
}

const firstWhere = (node: CaptionNode, test: (n: CaptionNode) => boolean): CaptionNode | undefined => {
    for (const n of nodesOf(node)) if (test(n)) return n;
    return undefined;
};

/** The deepest nodes satisfying `test`: those with no descendant that also does. */
const deepestWhere = (root: CaptionNode, test: (n: CaptionNode) => boolean): CaptionNode[] => {
    const found: CaptionNode[] = [];
    const visit = (node: CaptionNode): boolean => {
        if (node.tag === '#text') return false;
        let below = false;
        for (const child of node.children) below = visit(child) || below;
        if (!below && test(node)) {
            found.push(node);
            return true;
        }
        return below;
    };
    visit(root);
    // Document order, which `visit` gives children-first within each branch.
    return found;
};

/** The non-empty text leaves of a subtree, outside controls, in order. */
const textLeaves = (node: CaptionNode): string[] => {
    if (node.tag === '#text') {
        const text = tidy(node.text);
        return text && !ICON_LIGATURE.test(text) ? [text] : [];
    }
    if (isControl(node)) return [];
    return node.children.flatMap(textLeaves);
};

// ─── Google Meet ─────────────────────────────────────────────────────────────

/**
 * Google Meet's caption area: a region labelled "Captions", holding one block
 * per speaker turn, each with the speaker's avatar, their name, and the text,
 * which grows while they talk. ASSUMPTION (verify live): the class names below
 * are Meet's obfuscated ones as recently published (`nMcdL` block, `NWpY1d`
 * name, `ygicle` text), with the earlier generation's (`TBMuR`, `zs7s8d`,
 * `iTTPOb`) kept as well. When neither is found, a block is any element holding
 * an avatar image and at least two pieces of text: the first is the name, the
 * rest the caption.
 */
export const MEET_CAPTION_SELECTORS = {
    // The labelled region only: a generic wrapper class could be on the page while
    // captions are off, which would read as "already on" and hide something else.
    roots: ['div[role="region"][aria-label="Captions" i]'],
    blockClasses: ['nMcdL', 'TBMuR'],
    speakerClasses: ['NWpY1d', 'zs7s8d', 'KcIKyf'],
    textClasses: ['ygicle', 'iTTPOb', 'bh44bd'],
    /** The toolbar button, by its label in English (the VP opens Meet with `hl=en`). */
    turnOnButton: 'button[aria-label^="Turn on captions" i]',
    turnOffButton: 'button[aria-label^="Turn off captions" i]',
} as const;

export function parseMeetCaptions(root: CaptionNode): CaptionEntry[] {
    const s = MEET_CAPTION_SELECTORS;
    const entries: CaptionEntry[] = [];
    const known = [...nodesOf(root)].filter((n) => n.tag !== '#text' && hasClass(n, s.blockClasses));
    if (known.length > 0) {
        for (const block of known) {
            const speakerNode = firstWhere(block, (n) => hasClass(n, s.speakerClasses));
            const textNode = firstWhere(block, (n) => hasClass(n, s.textClasses));
            const speaker = speakerNode ? tidy(captionText(speakerNode)) : '';
            const text = textNode ? tidy(captionText(textNode)) : '';
            if (speaker && text) entries.push({ elementId: block.id, speaker, text });
        }
        return entries;
    }
    // Structure only: an avatar and at least two pieces of text.
    const blocks = deepestWhere(
        root,
        (n) => firstWhere(n, (d) => d.tag === 'img') !== undefined && textLeaves(n).length >= 2,
    );
    for (const block of blocks) {
        const [speaker, ...rest] = textLeaves(block);
        const text = tidy(rest.join(' '));
        if (speaker && text) entries.push({ elementId: block.id, speaker, text });
    }
    return entries;
}

/** Hides Meet's caption area from the picture; Meet keeps writing to it. */
export const MEET_CAPTION_HIDE_CSS =
    'div[role="region"][aria-label="Captions" i] { opacity: 0 !important; pointer-events: none !important; }';

const waitForRoot = async (page: Page, roots: readonly string[], ms: number): Promise<boolean> => {
    try {
        await page.waitForSelector(roots.join(', '), { state: 'attached', timeout: ms });
        return true;
    } catch {
        return false;
    }
};

const rootPresent = async (page: Page, roots: readonly string[]): Promise<boolean> =>
    page
        .evaluate((sels: readonly string[]) => sels.some((s) => {
            try {
                return document.querySelector(s) !== null;
            } catch {
                return false;
            }
        }), roots)
        .catch(() => false);

/**
 * Meet: any participant, a guest included, can turn captions on for themselves;
 * the host has no switch that stops it, and it is not expected to be announced
 * to anyone (not checked live). The toolbar's captions button is pressed, or
 * failing it, on the first attempt only, Meet's own shortcut, `c`, with the focus
 * taken off any text field first so the letter is not typed into one.
 * `unavailable` when no caption area appears, as where Meet offers no captions
 * for the meeting's language.
 */
async function turnOnMeetCaptions(page: Page, attempt: number): Promise<CaptionTurnOn> {
    const s = MEET_CAPTION_SELECTORS;
    try {
        if (await rootPresent(page, s.roots)) return 'already-on';
        const button = page.locator(s.turnOnButton).first();
        if ((await button.count()) > 0 && (await button.isVisible().catch(() => false))) {
            await button.click({ timeout: 3000 });
        } else if (attempt === 1 && (await page.locator(s.turnOffButton).count()) === 0) {
            // The shortcut only on the first attempt, made at admission before the
            // chat is opened: a later one could take the focus from a chat post
            // being typed (google-meet.ts types into the composer).
            await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur?.());
            await page.keyboard.press('c');
        }
        return (await waitForRoot(page, s.roots, 6000)) ? 'on' : 'unavailable';
    } catch {
        return 'failed';
    }
}

export const GOOGLE_MEET_CAPTIONS: CaptionPlatform = {
    name: 'google-meet',
    rootSelectors: MEET_CAPTION_SELECTORS.roots,
    hideCss: MEET_CAPTION_HIDE_CSS,
    parse: parseMeetCaptions,
    cleanName: (raw) => cleanMeetParticipantName(raw),
    turnOn: turnOnMeetCaptions,
};

// ─── Microsoft Teams ─────────────────────────────────────────────────────────

/**
 * The Teams web client's live captions: a caption area under the meeting stage,
 * each line with the speaker's name (`data-tid="author"`) and the text
 * (`data-tid="closed-caption-text"`). ASSUMPTION (verify live): those data-tid
 * values and the caption area's, which are the hooks Teams' own markup has
 * carried; data-tid values are what the rest of the Teams handler relies on
 * (teams.ts), being far steadier than its class names.
 */
export const TEAMS_CAPTION_SELECTORS = {
    roots: [
        '[data-tid="closed-caption-v2-window-wrapper"]',
        '[data-tid="closed-captions-renderer"]',
        '[data-tid="closed-caption-renderer-wrapper"]',
    ],
    author: 'author',
    text: 'closed-caption-text',
    /** The toolbar's More button. */
    moreButton: ['#callingButtons-showMoreBtn', 'button[data-tid="more-button"]', 'button[aria-label="More" i]', 'button[aria-label^="More options" i]'],
    /** The captions items on the More menu, or under its Language and speech submenu. */
    captionsItem: ['#closed-captions-button', '[data-tid="closed-captions-button"]'],
    languageItem: ['#LanguageSpeechMenuControl-id', '[data-tid="LanguageSpeechMenuControl-id"]'],
} as const;

/** The labels of a menu item that turns captions on: "Captions" on the anonymous client's More menu. */
export const TEAMS_CAPTIONS_ITEM_TEXT = /^(?:turn on (?:live )?captions|show live captions|live captions|captions)$/i;
export const TEAMS_LANGUAGE_ITEM_TEXT = /^language and speech$/i;

export function parseTeamsCaptions(root: CaptionNode): CaptionEntry[] {
    const s = TEAMS_CAPTION_SELECTORS;
    const tid = (n: CaptionNode, value: string): boolean => n.attrs['data-tid'] === value;
    const lines = deepestWhere(
        root,
        (n) => firstWhere(n, (d) => tid(d, s.author)) !== undefined && firstWhere(n, (d) => tid(d, s.text)) !== undefined,
    );
    const entries: CaptionEntry[] = [];
    for (const line of lines) {
        const speaker = tidy(captionText(firstWhere(line, (d) => tid(d, s.author)) as CaptionNode));
        const text = tidy(captionText(firstWhere(line, (d) => tid(d, s.text)) as CaptionNode));
        if (speaker && text) entries.push({ elementId: line.id, speaker, text });
    }
    return entries;
}

/** Hides the Teams caption area from the picture; Teams keeps writing to it. */
export const TEAMS_CAPTION_HIDE_CSS = `${TEAMS_CAPTION_SELECTORS.roots.join(', ')} { opacity: 0 !important; pointer-events: none !important; }`;

/** A Teams display name as captions show it, without the decorations the roster may not carry. */
export function cleanTeamsCaptionName(raw: string): string | null {
    const name = raw.replace(/\s+/g, ' ').trim();
    if (!name || name.length > 100) return null;
    return name;
}

/**
 * Runs IN THE PAGE: marks the first visible menu item whose label matches, and
 * returns its label, or null. Menu items only, so nothing in the meeting stage
 * or the chat is ever chosen.
 */
export function markTeamsMenuItemInPage(args: { pattern: string; flags: string; mark: string }): string | null {
    const pattern = new RegExp(args.pattern, args.flags);
    for (const el of Array.from(document.querySelectorAll('[role^="menuitem"]'))) {
        const r = (el as HTMLElement).getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        const label = ((el as HTMLElement).innerText || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        if (!pattern.test(label)) continue;
        if (el.getAttribute('aria-checked') === 'true') return null;
        el.setAttribute(args.mark, '1');
        return label;
    }
    return null;
}

const TEAMS_MENU_MARK = 'data-lma-captions-item';

/**
 * Teams: captions are a per-person view, turned on from the toolbar's More menu
 * ("Captions" on the anonymous light-meetings client, "Language and speech" ›
 * "Turn on live captions" on the full client). Nobody else is told. The
 * organiser's meeting policy can withhold live captions; the item is then
 * missing or does nothing, and this returns `unavailable`. The menu is closed
 * again (Escape) whatever happened.
 */
async function turnOnTeamsCaptions(page: Page, _attempt: number): Promise<CaptionTurnOn> {
    const s = TEAMS_CAPTION_SELECTORS;
    const clickFirst = async (selectors: readonly string[]): Promise<boolean> => {
        for (const selector of selectors) {
            const el = page.locator(selector).first();
            if ((await el.count()) > 0 && (await el.isVisible().catch(() => false))) {
                await el.click({ timeout: 3000 });
                return true;
            }
        }
        return false;
    };
    const clickItem = async (ids: readonly string[], text: RegExp): Promise<boolean> => {
        if (await clickFirst(ids)) return true;
        const label = await page
            .evaluate(markTeamsMenuItemInPage, { pattern: text.source, flags: text.flags, mark: TEAMS_MENU_MARK })
            .catch(() => null);
        if (!label) return false;
        await page.locator(`[${TEAMS_MENU_MARK}="1"]`).first().click({ timeout: 3000 });
        await page
            .evaluate((mark) => document.querySelectorAll(`[${mark}]`).forEach((el) => el.removeAttribute(mark)), TEAMS_MENU_MARK)
            .catch(() => undefined);
        return true;
    };
    try {
        if (await rootPresent(page, s.roots)) return 'already-on';
        if (!(await clickFirst(s.moreButton))) return 'unavailable';
        await page.waitForTimeout(800);
        let clicked = await clickItem(s.captionsItem, TEAMS_CAPTIONS_ITEM_TEXT);
        if (!clicked && (await clickItem(s.languageItem, TEAMS_LANGUAGE_ITEM_TEXT))) {
            await page.waitForTimeout(800);
            clicked = await clickItem(s.captionsItem, TEAMS_CAPTIONS_ITEM_TEXT);
        }
        await page.keyboard.press('Escape').catch(() => undefined);
        if (!clicked) return 'unavailable';
        return (await waitForRoot(page, s.roots, 6000)) ? 'on' : 'unavailable';
    } catch {
        await page.keyboard.press('Escape').catch(() => undefined);
        return 'failed';
    }
}

export const TEAMS_CAPTIONS: CaptionPlatform = {
    name: 'teams',
    rootSelectors: TEAMS_CAPTION_SELECTORS.roots,
    hideCss: TEAMS_CAPTION_HIDE_CSS,
    parse: parseTeamsCaptions,
    cleanName: cleanTeamsCaptionName,
    turnOn: turnOnTeamsCaptions,
};
