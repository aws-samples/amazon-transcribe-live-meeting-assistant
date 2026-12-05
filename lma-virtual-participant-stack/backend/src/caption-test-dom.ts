/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A stand-in DOM for the caption tests (caption-platforms.test.ts,
 * consent-captions.test.ts): enough of `document` and `window` for the
 * in-page functions of caption-platforms.ts to run against synthetic markup
 * in Node, exactly as they run in Chromium. Used by tests only.
 *
 * Text is laid out simply, so the in-page geometry can be checked: each text
 * node is a row of its own, 30 px below the one before it, and each character
 * is 10 px wide and 20 px tall.
 */

export const CHAR_WIDTH = 10;
export const ROW_HEIGHT = 30;
export const TEXT_HEIGHT = 20;

export class FakeText {
    readonly nodeType = 3;
    /** The row this node is laid out on (inPage sets it). */
    row = 0;
    constructor(public textContent: string) {}
    get data(): string {
        return this.textContent;
    }
}

export class FakeElement {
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
export function parseHtml(html: string): FakeElement {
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

export function* elementsOf(el: FakeElement): Generator<FakeElement> {
    for (const child of el.childNodes) {
        if (child instanceof FakeElement) {
            yield child;
            yield* elementsOf(child);
        }
    }
}

function* textsOf(el: FakeElement): Generator<FakeText> {
    for (const child of el.childNodes) {
        if (child instanceof FakeText) yield child;
        else yield* textsOf(child);
    }
}

interface Rect {
    x: number;
    y: number;
    left: number;
    top: number;
    right: number;
    bottom: number;
    width: number;
    height: number;
}

const rect = (left: number, top: number, width: number, height: number): Rect => ({
    x: left,
    y: top,
    left,
    top,
    right: left + width,
    bottom: top + height,
    width,
    height,
});

/** A Range over the laid-out text: from one text position to another, in document order. */
class FakeRange {
    private start: { node: FakeText; offset: number } | null = null;
    private end: { node: FakeText; offset: number } | null = null;
    constructor(private readonly order: FakeText[]) {}
    setStart(node: FakeText, offset: number): void {
        this.start = { node, offset };
    }
    setEnd(node: FakeText, offset: number): void {
        this.end = { node, offset };
    }
    selectNodeContents(node: FakeText): void {
        this.start = { node, offset: 0 };
        this.end = { node, offset: node.data.length };
    }
    getClientRects(): Rect[] {
        if (!this.start || !this.end) return [];
        const from = this.order.indexOf(this.start.node);
        const to = this.order.indexOf(this.end.node);
        const rects: Rect[] = [];
        for (let i = from; i <= to && i >= 0; i += 1) {
            const node = this.order[i];
            const a = i === from ? this.start.offset : 0;
            const b = i === to ? this.end.offset : node.data.length;
            if (b > a) rects.push(rect(a * CHAR_WIDTH, node.row * ROW_HEIGHT, (b - a) * CHAR_WIDTH, TEXT_HEIGHT));
        }
        return rects;
    }
}

/** Every element added to the page by an in-page function (the masks), by id. */
export interface FakePageExtras {
    added: Map<string, { childCount: number; boxes: Array<{ left: number; top: number; width: number; height: number }> }>;
}

/** Runs `fn` with `document` and `window` standing in for a page holding `html`. */
export function inPage<T>(html: string, fn: (body: FakeElement, extras: FakePageExtras) => T): T {
    const g = globalThis as unknown as { document?: unknown; window?: unknown; NodeFilter?: unknown };
    const before = { document: g.document, window: g.window, NodeFilter: g.NodeFilter };
    const body = parseHtml(html);
    const order = [...textsOf(body)];
    order.forEach((node, index) => {
        node.row = index;
    });
    const extras: FakePageExtras = { added: new Map() };
    g.window = { innerWidth: 1280, innerHeight: 720 };
    g.NodeFilter = { SHOW_TEXT: 4 };
    g.document = {
        body: {
            appendChild: (layer: { id: string; children: Array<{ style: { cssText: string } }> }) => {
                const boxes = layer.children.map((child) => {
                    const px = (name: string) => Number(new RegExp(`${name}:(-?[\\d.]+)px`).exec(child.style.cssText)?.[1] ?? NaN);
                    return { left: px('left'), top: px('top'), width: px('width'), height: px('height') };
                });
                extras.added.set(layer.id, { childCount: layer.children.length, boxes });
            },
        },
        documentElement: {},
        head: {
            appendChild: (style: { id: string; textContent?: string }) => {
                extras.added.set(style.id, { childCount: 0, boxes: [] });
            },
        },
        querySelector: (selector: string) => [...elementsOf(body)].find((el) => matches(el, selector)) ?? null,
        querySelectorAll: (selector: string) => {
            const attribute = /^\[([\w-]+)\]$/.exec(selector);
            if (attribute) return [...elementsOf(body)].filter((el) => el.getAttribute(attribute[1]) !== null);
            return [...elementsOf(body)].filter((el) => matches(el, selector));
        },
        getElementById: (id: string) => (extras.added.has(id) ? { remove: () => extras.added.delete(id) } : null),
        createElement: () => {
            const children: Array<{ style: { cssText: string } }> = [];
            return {
                id: '',
                style: { cssText: '' },
                children,
                appendChild: (child: { style: { cssText: string } }) => children.push(child),
            };
        },
        createTreeWalker: (root: FakeElement) => {
            const nodes = [...textsOf(root)];
            let i = -1;
            return { nextNode: () => nodes[++i] ?? null };
        },
        createRange: () => new FakeRange(order),
    };
    try {
        return fn(body, extras);
    } finally {
        g.document = before.document;
        g.window = before.window;
        g.NodeFilter = before.NodeFilter;
    }
}
