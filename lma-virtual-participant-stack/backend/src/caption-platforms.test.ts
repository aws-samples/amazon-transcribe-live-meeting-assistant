/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reading caption lines from the page (caption-platforms.ts, caption-reader.ts),
 * on synthetic markup modelled on Google Meet's and Microsoft Teams' caption
 * areas. No real meeting's content is used. The fixtures are turned into a
 * minimal stand-in DOM, which the in-page snapshot runs against exactly as it
 * runs in Chromium, and the platform parsers then read the snapshot. What these
 * cannot show is that the live pages still carry this markup; that is the live
 * check described in docs/virtual-participant.md.
 */
import { strict as assert } from 'node:assert';
import { describe, it } from 'node:test';
import {
    CAPTION_SNAPSHOT_ATTRIBUTES,
    CaptionNode,
    CaptionPlatform,
    GOOGLE_MEET_CAPTIONS,
    MEET_CAPTION_SELECTORS,
    TEAMS_CAPTIONS,
    TEAMS_CAPTIONS_ITEM_TEXT,
    TEAMS_CAPTION_SELECTORS,
    captionBoxInPage,
    markTeamsMenuItemInPage,
    parseMeetCaptions,
    parseTeamsCaptions,
    snapshotCaptionsInPage,
} from './caption-platforms.js';
import { CaptionLine, CaptionLineTracker, CaptionReader } from './caption-reader.js';

// ─── A stand-in DOM, enough for the snapshot ─────────────────────────────────

class FakeText {
    readonly nodeType = 3;
    constructor(public textContent: string) {}
}

class FakeElement {
    readonly nodeType = 1;
    readonly childNodes: Array<FakeElement | FakeText> = [];
    isConnected = true;
    constructor(
        readonly tagName: string,
        readonly attrs: Record<string, string>,
    ) {}
    getAttribute(name: string): string | null {
        return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
    }
    setAttribute(name: string, value: string): void {
        this.attrs[name] = value;
    }
    removeAttribute(name: string): void {
        delete this.attrs[name];
    }
    getBoundingClientRect() {
        return { x: 10, y: 900, width: 600, height: 40 };
    }
    get innerText(): string {
        return this.childNodes.map((c) => (c instanceof FakeText ? c.textContent : c.innerText)).join('');
    }
}

const VOID = new Set(['img', 'br', 'input']);
const decode = (s: string): string =>
    // `&amp;` last, so `&amp;lt;` reads as `&lt;` rather than `<`.
    s.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&');

/** Well-formed synthetic HTML into FakeElements, under a root `body`. */
function parseHtml(html: string): FakeElement {
    const root = new FakeElement('BODY', {});
    const stack: FakeElement[] = [root];
    const token = /<(\/?)([a-zA-Z][\w-]*)((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'))?)*)\s*(\/?)>|([^<]+)/g;
    for (const m of html.matchAll(token)) {
        const [, closing, tag, attrText, selfClosing, text] = m;
        const top = stack[stack.length - 1];
        if (text !== undefined) {
            if (text.trim()) top.childNodes.push(new FakeText(decode(text)));
            continue;
        }
        if (closing) {
            stack.pop();
            continue;
        }
        const attrs: Record<string, string> = {};
        for (const a of (attrText ?? '').matchAll(/([^\s=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'))?/g)) {
            attrs[a[1]] = decode(a[2] ?? a[3] ?? '');
        }
        const el = new FakeElement(tag.toUpperCase(), attrs);
        top.childNodes.push(el);
        if (!selfClosing && !VOID.has(tag.toLowerCase())) stack.push(el);
    }
    return root;
}

/** Whether an element matches one compound selector: tag, #id, .class and [attr="v" i] parts. */
function matches(el: FakeElement, selector: string): boolean {
    const tag = /^[a-z]+/i.exec(selector)?.[0];
    if (tag && el.tagName.toLowerCase() !== tag.toLowerCase()) return false;
    for (const [, id] of selector.matchAll(/#([\w-]+)/g)) if (el.getAttribute('id') !== id) return false;
    const classes = (el.getAttribute('class') ?? '').split(/\s+/);
    for (const [, cls] of selector.matchAll(/\.([\w-]+)/g)) if (!classes.includes(cls)) return false;
    for (const [, name, op, value, flag] of selector.matchAll(/\[([\w-]+)(?:(\^?=)"([^"]*)"(?:\s+(i))?)?\]/g)) {
        const actual = el.getAttribute(name);
        if (actual === null) return false;
        if (op === undefined) continue;
        const [a, v] = flag ? [actual.toLowerCase(), value.toLowerCase()] : [actual, value];
        if (op === '=' ? a !== v : !a.startsWith(v)) return false;
    }
    return true;
}

function* elementsOf(el: FakeElement): Generator<FakeElement> {
    for (const child of el.childNodes) {
        if (child instanceof FakeElement) {
            yield child;
            yield* elementsOf(child);
        }
    }
}

/** Runs `fn` with `document` and `window` standing in for a page holding `html`. */
function inPage<T>(html: string, fn: (body: FakeElement) => T): T {
    const g = globalThis as unknown as { document?: unknown; window?: unknown };
    const before = { document: g.document, window: g.window };
    const body = parseHtml(html);
    g.window = {};
    g.document = {
        querySelector: (selector: string) => [...elementsOf(body)].find((el) => matches(el, selector)) ?? null,
        querySelectorAll: (selector: string) => [...elementsOf(body)].filter((el) => matches(el, selector)),
    };
    try {
        return fn(body);
    } finally {
        g.document = before.document;
        g.window = before.window;
    }
}

const snapshot = (platform: CaptionPlatform): CaptionNode | null =>
    snapshotCaptionsInPage({ roots: platform.rootSelectors, attributes: CAPTION_SNAPSHOT_ATTRIBUTES, maxNodes: 600, maxText: 2000 });

// ─── Fixtures ────────────────────────────────────────────────────────────────

/** Google Meet's caption region: one block per speaker turn, avatar, name, growing text. */
const MEET_CAPTIONS = `
<div class="a4cQT">
  <div role="region" aria-label="Captions" tabindex="0" class="iOzk7">
    <div class="nMcdL bj4p3b" jsname="tgaKEf">
      <div class="adE6rb M6cG9d">
        <img class="Z6byG r6DyN" src="data:," alt="">
        <div class="KcIKyf jxFHg"><span class="NWpY1d">Ana Ruiz</span></div>
      </div>
      <div class="ygicle VbkSUe">We should ship the release on Thursday. <span>After the review.</span></div>
    </div>
    <div class="nMcdL bj4p3b" jsname="tgaKEf">
      <div class="adE6rb M6cG9d">
        <img class="Z6byG r6DyN" src="data:," alt="">
        <div class="KcIKyf jxFHg"><span class="NWpY1d">You</span></div>
      </div>
      <div class="ygicle VbkSUe">Thanks, noted.</div>
    </div>
    <div class="nMcdL bj4p3b" jsname="tgaKEf">
      <div class="adE6rb M6cG9d">
        <img class="Z6byG r6DyN" src="data:," alt="">
        <div class="KcIKyf jxFHg"><span class="NWpY1d">Sam Lee</span></div>
      </div>
      <div class="ygicle VbkSUe">The dashboard numbers look better &amp; faster.</div>
    </div>
    <button class="VfPpkd-Bz112c" aria-label="Jump to bottom"><i class="google-symbols">arrow_downward</i></button>
  </div>
</div>`;

/** The same region after Meet renamed every class: only the structure is left to go on. */
const MEET_CAPTIONS_RENAMED = `
<div role="region" aria-label="Captions">
  <div class="q1">
    <div class="q2"><img class="q3" src="data:,"><div class="q4"><span class="q5">Ana Ruiz</span></div><button aria-label="Pin">Pin</button></div>
    <div class="q6"><span>We should ship the release</span> <span>on Thursday.</span></div>
  </div>
  <div class="q1">
    <div class="q2"><img class="q3" src="data:,"><div class="q4"><span class="q5">Sam Lee</span></div></div>
    <div class="q6">The dashboard numbers look better.</div>
  </div>
  <div class="q7"><button aria-label="Caption settings"><i>settings</i> Settings</button></div>
</div>`;

/** The Teams caption area: one line per utterance, author and text marked by data-tid. */
const TEAMS_CAPTIONS_HTML = `
<div data-tid="closed-caption-v2-window-wrapper" class="fui-Flex">
  <div data-tid="closed-captions-renderer" role="log" aria-live="polite">
    <div class="fui-ChatMessageCompact ui-chat__item">
      <div class="fui-ChatMessageCompact__avatar"><span role="img" aria-label="Ana Ruiz">AR</span></div>
      <div class="fui-ChatMessageCompact__body">
        <div class="ui-chat__message__author"><span data-tid="author">Ana Ruiz</span></div>
        <span data-tid="closed-caption-text" dir="auto">We should ship the release on Thursday.</span>
      </div>
    </div>
    <div class="fui-ChatMessageCompact ui-chat__item">
      <div class="fui-ChatMessageCompact__avatar"><span role="img" aria-label="Sam Lee (Guest)">SL</span></div>
      <div class="fui-ChatMessageCompact__body">
        <div class="ui-chat__message__author"><span data-tid="author">Sam Lee (Guest)</span></div>
        <span data-tid="closed-caption-text" dir="auto">The dashboard numbers look better.</span>
      </div>
    </div>
    <div class="fui-ChatMessageCompact ui-chat__item">
      <div class="fui-ChatMessageCompact__body">
        <div class="ui-chat__message__author"><span data-tid="author">LMA - Bob</span></div>
        <span data-tid="closed-caption-text" dir="auto">Hello, I am the meeting assistant.</span>
      </div>
    </div>
  </div>
</div>`;

const lines = (entries: { speaker: string; text: string }[]) => entries.map(({ speaker, text }) => [speaker, text]);

// ─── Google Meet ─────────────────────────────────────────────────────────────

describe('Google Meet captions', () => {
    it('reads each block\'s speaker and text, without the controls', () => {
        const tree = inPage(MEET_CAPTIONS, () => snapshot(GOOGLE_MEET_CAPTIONS));
        assert.ok(tree);
        assert.deepEqual(lines(parseMeetCaptions(tree)), [
            ['Ana Ruiz', 'We should ship the release on Thursday. After the review.'],
            ['You', 'Thanks, noted.'],
            ['Sam Lee', 'The dashboard numbers look better & faster.'],
        ]);
    });

    it('falls back to the block structure when the class names change', () => {
        const tree = inPage(MEET_CAPTIONS_RENAMED, () => snapshot(GOOGLE_MEET_CAPTIONS));
        assert.ok(tree);
        assert.deepEqual(lines(parseMeetCaptions(tree)), [
            ['Ana Ruiz', 'We should ship the release on Thursday.'],
            ['Sam Lee', 'The dashboard numbers look better.'],
        ]);
    });

    it('finds no caption area while captions are off', () => {
        assert.equal(inPage('<div role="main"><div class="tile">Ana Ruiz</div></div>', () => snapshot(GOOGLE_MEET_CAPTIONS)), null);
        // A wrapper Meet may keep on the page while captions are off is not the caption area.
        assert.equal(inPage('<div class="a4cQT"><div class="iOzk7"></div></div>', () => snapshot(GOOGLE_MEET_CAPTIONS)), null);
        assert.ok(!GOOGLE_MEET_CAPTIONS.hideCss.includes('.a4cQT'));
    });

    it('gives each block the same number on every reading, and finds it on screen', () => {
        inPage(MEET_CAPTIONS, () => {
            const first = parseMeetCaptions(snapshot(GOOGLE_MEET_CAPTIONS) as CaptionNode);
            const second = parseMeetCaptions(snapshot(GOOGLE_MEET_CAPTIONS) as CaptionNode);
            assert.deepEqual(first.map((e) => e.elementId), second.map((e) => e.elementId));
            assert.equal(new Set(first.map((e) => e.elementId)).size, 3);
            assert.deepEqual(captionBoxInPage(first[0].elementId), { x: 10, y: 900, width: 600, height: 40 });
            assert.equal(captionBoxInPage(999_999), null);
        });
    });

    it('uses the c shortcut only on the first attempt, when no captions button is found', async () => {
        const pressed: string[] = [];
        const none = { first: () => none, count: async () => 0, isVisible: async () => false, click: async () => undefined };
        const page = {
            locator: () => none,
            evaluate: async () => false,
            keyboard: { press: async (key: string) => void pressed.push(key) },
            waitForSelector: async () => {
                throw new Error('timeout');
            },
        };
        assert.equal(await GOOGLE_MEET_CAPTIONS.turnOn(page as any, 1), 'unavailable');
        assert.deepEqual(pressed, ['c']);
        assert.equal(await GOOGLE_MEET_CAPTIONS.turnOn(page as any, 2), 'unavailable');
        assert.deepEqual(pressed, ['c'], 'a retry, made while the chat may be in use, presses no key');
    });

    it('hides the caption region from the picture and turns captions on from the toolbar button', () => {
        assert.match(GOOGLE_MEET_CAPTIONS.hideCss, /aria-label="Captions" i\]/);
        assert.match(GOOGLE_MEET_CAPTIONS.hideCss, /opacity: 0 !important/);
        assert.equal(MEET_CAPTION_SELECTORS.turnOnButton, 'button[aria-label^="Turn on captions" i]');
    });
});

// ─── Microsoft Teams ─────────────────────────────────────────────────────────

describe('Teams captions', () => {
    it('reads each line\'s author and text', () => {
        const tree = inPage(TEAMS_CAPTIONS_HTML, () => snapshot(TEAMS_CAPTIONS));
        assert.ok(tree);
        assert.equal(tree.attrs['data-tid'], 'closed-caption-v2-window-wrapper');
        assert.deepEqual(lines(parseTeamsCaptions(tree)), [
            ['Ana Ruiz', 'We should ship the release on Thursday.'],
            ['Sam Lee (Guest)', 'The dashboard numbers look better.'],
            ['LMA - Bob', 'Hello, I am the meeting assistant.'],
        ]);
    });

    it('finds the caption area under any of its known wrappers', () => {
        const inner = TEAMS_CAPTIONS_HTML.replace('data-tid="closed-caption-v2-window-wrapper"', 'data-tid="other"');
        const tree = inPage(inner, () => snapshot(TEAMS_CAPTIONS));
        assert.equal(tree?.attrs['data-tid'], 'closed-captions-renderer');
        assert.equal(parseTeamsCaptions(tree as CaptionNode).length, 3);
    });

    it('reads nothing from a line without an author', () => {
        const html = '<div data-tid="closed-captions-renderer"><span data-tid="closed-caption-text">Orphan words here now.</span></div>';
        assert.deepEqual(parseTeamsCaptions(inPage(html, () => snapshot(TEAMS_CAPTIONS)) as CaptionNode), []);
    });

    it('turns captions on from a menu item, and never from anything else', () => {
        const menu = `
<div role="menu">
  <div role="menuitem">Meeting info</div>
  <div role="menuitem">Show chat bubbles</div>
  <div role="menuitemcheckbox" aria-checked="false">Captions</div>
</div>
<button aria-label="Captions settings">Captions</button>`;
        inPage(menu, (body) => {
            const label = markTeamsMenuItemInPage({ pattern: TEAMS_CAPTIONS_ITEM_TEXT.source, flags: TEAMS_CAPTIONS_ITEM_TEXT.flags, mark: 'data-x' });
            assert.equal(label, 'Captions');
            const marked = [...elementsOf(body)].filter((el) => el.getAttribute('data-x') === '1');
            assert.deepEqual(marked.map((el) => el.getAttribute('role')), ['menuitemcheckbox']);
        });
        const alreadyOn = menu.replace('aria-checked="false"', 'aria-checked="true"');
        inPage(alreadyOn, () => {
            assert.equal(markTeamsMenuItemInPage({ pattern: TEAMS_CAPTIONS_ITEM_TEXT.source, flags: TEAMS_CAPTIONS_ITEM_TEXT.flags, mark: 'data-x' }), null);
        });
    });

    it('hides every caption wrapper from the picture', () => {
        for (const root of TEAMS_CAPTION_SELECTORS.roots) assert.ok(TEAMS_CAPTIONS.hideCss.includes(root), root);
    });
});

// ─── Lines over time ─────────────────────────────────────────────────────────

describe('caption lines over successive readings', () => {
    const own = (name: string) => ['you', 'lma - bob'].includes(name.toLowerCase());
    const entry = (elementId: number, speaker: string, text: string) => ({ elementId, speaker, text });

    it('reports a line when it appears and each time its text grows, never the VP\'s own', () => {
        const tracker = new CaptionLineTracker('google-meet', (raw) => raw.trim() || null, own);
        const first = tracker.update([entry(1, 'Ana Ruiz', 'We should'), entry(2, 'You', 'Thanks')], 1000);
        assert.deepEqual(first.map((l) => [l.key, l.speakerName, l.text, l.firstSeenAt]), [['google-meet:1', 'Ana Ruiz', 'We should', 1000]]);
        assert.deepEqual(tracker.update([entry(1, 'Ana Ruiz', 'We should')], 2000), [], 'unchanged');
        const grown = tracker.update([entry(1, 'Ana Ruiz', 'We should ship it')], 3000);
        assert.deepEqual(
            grown.map((l): Partial<CaptionLine> => ({ key: l.key, text: l.text, timestamp: l.timestamp, firstSeenAt: l.firstSeenAt, platform: l.platform })),
            [{ key: 'google-meet:1', text: 'We should ship it', timestamp: 3000, firstSeenAt: 1000, platform: 'google-meet' }],
        );
    });

    it('treats a line seen again after it left the screen as new', () => {
        const tracker = new CaptionLineTracker('teams', (raw) => raw, own);
        tracker.update([entry(5, 'Sam Lee', 'Hello there everyone')], 1000);
        tracker.update([], 2000);
        assert.equal(tracker.update([entry(5, 'Sam Lee', 'Hello there everyone')], 3000)[0]?.firstSeenAt, 3000);
    });
});

// ─── The reader ──────────────────────────────────────────────────────────────

/** A page that answers the reader's in-page functions from the fixture. */
function fakePage(initialHtml: string) {
    let html = initialHtml;
    const calls: string[] = [];
    let style = '';
    const page = {
        isClosed: () => false,
        once: () => undefined,
        evaluate: async (fn: unknown, arg: any) => {
            if (fn === snapshotCaptionsInPage) {
                calls.push('snapshot');
                return inPage(html, () => snapshotCaptionsInPage(arg));
            }
            if (fn === captionBoxInPage) return { x: 1, y: 2, width: 3, height: 4 };
            // The style toggle.
            calls.push(arg.hide ? 'hide' : 'show');
            style = arg.hide ? arg.css : '';
            return undefined;
        },
    };
    return { page, calls, style: () => style, setHtml: (next: string) => void (html = next) };
}

const stubPlatform = (base: CaptionPlatform): CaptionPlatform => ({ ...base, turnOn: async () => 'on' });

describe('the caption reader', () => {
    it('hides the captions before turning them on, and reads the page only while a consumer accepts lines', async () => {
        const fake = fakePage(TEAMS_CAPTIONS_HTML);
        const reader = new CaptionReader(stubPlatform(TEAMS_CAPTIONS), { isOwnName: (n) => n === 'LMA - Bob' });
        let accepting = false;
        const got: CaptionLine[] = [];
        reader.addListener({ accepting: () => accepting, onLine: (line) => got.push(line) });
        const result = await reader.start(fake.page as any);
        reader.stop();
        assert.equal(result, 'on');
        assert.equal(fake.calls[0], 'hide');
        assert.equal(fake.style(), TEAMS_CAPTIONS.hideCss);

        await (reader as any).tick();
        assert.ok(!fake.calls.includes('snapshot'), 'nothing is read while nobody accepts lines');
        assert.equal(got.length, 0);

        accepting = true;
        await (reader as any).tick();
        assert.equal(got.length, 0, 'what is on screen when lines start being wanted was said before then');

        // A new line appears, and an old one grows: only the new one is passed on.
        fake.setHtml(
            TEAMS_CAPTIONS_HTML.replace('look better.', 'look better than before.').replace(
                '</div>\n  </div>\n</div>',
                '</div>\n    <div class="fui-ChatMessageCompact"><span data-tid="author">Priya Shah</span>' +
                    '<span data-tid="closed-caption-text">A new line said after consent.</span></div>\n  </div>\n</div>',
            ),
        );
        await (reader as any).tick();
        assert.deepEqual(got.map((l) => [l.speakerName, l.text, l.platform]), [
            ['Priya Shah', 'A new line said after consent.', 'teams'],
        ]);

        // Paused and resumed: whatever is then on screen is again taken as already there.
        accepting = false;
        await (reader as any).tick();
        accepting = true;
        await (reader as any).tick();
        assert.equal(got.length, 1);
        assert.deepEqual(await reader.boxOf(got[0].key), { x: 1, y: 2, width: 3, height: 4 });
        assert.equal(await reader.boxOf('teams:0'), null, 'a line no longer on screen');
    });

    it('shows the captions in the picture only while a caller needs them', async () => {
        const fake = fakePage(MEET_CAPTIONS);
        const reader = new CaptionReader(stubPlatform(GOOGLE_MEET_CAPTIONS), { isOwnName: () => false });
        await reader.start(fake.page as any);
        reader.stop();
        const during = await reader.whileShown(async () => fake.style());
        assert.equal(during, '');
        assert.equal(fake.style(), GOOGLE_MEET_CAPTIONS.hideCss);
    });

    it('gives up after three attempts when the meeting has no captions', async () => {
        const fake = fakePage('<div></div>');
        const reader = new CaptionReader({ ...GOOGLE_MEET_CAPTIONS, turnOn: async () => 'unavailable' }, { isOwnName: () => false });
        assert.equal(await reader.start(fake.page as any), 'unavailable');
        reader.stop();
        assert.equal(reader.state, 'idle');
        (reader as any).lastAttemptAt = 0;
        reader.addListener({ accepting: () => true, onLine: () => undefined });
        await (reader as any).tick();
        (reader as any).lastAttemptAt = 0;
        await (reader as any).tick();
        assert.equal(reader.state, 'unavailable');
    });
});
