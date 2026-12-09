/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reads the meeting platform's live captions from the page, as a stream of
 * caption lines: who is speaking, what they said, when, on which platform.
 *
 * The reader knows nothing about what a line is used for. Its consumers each
 * register a listener with an `accepting` test, and the page is read only while
 * at least one of them accepts lines; each is given only the lines that first
 * appeared while it was accepting. Two consumers are wired by
 * caption-runtime.ts: the voice naming in caption-naming.ts, which accepts
 * lines only while the meeting is being transcribed, and the spoken consent
 * replies in consent-captions.ts, which accepts them while the meeting's
 * consent flow reads replies from the captions, before consent too. A consumer
 * that may see lines before the meeting's consent is settled must keep only
 * what it needs and log none of the text.
 *
 * Captions are turned on as soon as the VP is in the meeting (start()), before
 * anything is posted in the chat, so they are already running when a consumer
 * starts accepting lines. They are hidden from the picture at the same time
 * (each platform's `hideCss`): the screen recording, the key frames, the consent
 * screenshots and the live view all show the meeting without them.
 *
 * `shootLine` takes the picture of one line kept as the evidence of a spoken
 * consent reply: only that line is shown for the moment it takes, the rest of
 * the caption area staying hidden, and the picture holds the speaker's name and the
 * reply's words only, with the rest of the line blacked out.
 *
 * Nothing the reader holds outlives the page: the lines on screen now, keyed by
 * the element that shows each one.
 */
import type { Page } from 'playwright-core';
import {
    CAPTION_SNAPSHOT_ATTRIBUTES,
    CaptionEntry,
    CaptionPlatform,
    CaptionPlatformName,
    CaptionTurnOn,
    captionBoxInPage,
    captionLineShownInPage,
    captionMasksInPage,
    captionReplyBoxInPage,
    snapshotCaptionsInPage,
} from './caption-platforms.js';
import { createLogger } from './logger.js';

const log = createLogger('caption-reader');

/** One caption line, as the reader's consumers get it. */
export interface CaptionLine {
    /** Stable for the line while it is on screen; an update to the line keeps it. */
    key: string;
    speakerName: string;
    text: string;
    /** Wall clock (ms) of this reading of the line. */
    timestamp: number;
    /** Wall clock (ms) the line was first read. */
    firstSeenAt: number;
    platform: CaptionPlatformName;
}

export interface CaptionListener {
    /**
     * Whether the consumer wants lines now. The page is read only while one
     * does, and a consumer is given only lines first read while it does.
     */
    accepting(): boolean;
    /** A line appeared, or its text changed. */
    onLine(line: CaptionLine): void;
}

/**
 * Turns successive readings of the caption area into line events: one when a
 * line first appears, one each time its text changes, none while it stays the
 * same. A line by one of the VP's own names, or with no readable name, is not
 * passed on. Pure, for the tests.
 */
export class CaptionLineTracker {
    private shown = new Map<string, { speaker: string; text: string; firstSeenAt: number }>();
    private ignored = new Set<string>();

    constructor(
        private readonly platform: CaptionPlatformName,
        private readonly cleanName: (raw: string) => string | null,
        private readonly isOwnName: (name: string) => boolean,
    ) {}

    update(entries: readonly CaptionEntry[], now: number): CaptionLine[] {
        const events: CaptionLine[] = [];
        const next = new Map<string, { speaker: string; text: string; firstSeenAt: number }>();
        const present = new Set(entries.map((entry) => `${this.platform}:${entry.elementId}`));
        for (const key of this.ignored) if (!present.has(key)) this.ignored.delete(key);
        for (const entry of entries) {
            const key = `${this.platform}:${entry.elementId}`;
            if (this.ignored.has(key)) continue;
            const speaker = this.cleanName(entry.speaker);
            if (!speaker || this.isOwnName(speaker)) continue;
            const before = this.shown.get(key);
            const firstSeenAt = before?.firstSeenAt ?? now;
            next.set(key, { speaker, text: entry.text, firstSeenAt });
            if (before !== undefined && before.text === entry.text && before.speaker === speaker) continue;
            events.push({ key, speakerName: speaker, text: entry.text, timestamp: now, firstSeenAt, platform: this.platform });
        }
        this.shown = next;
        return events;
    }

    /**
     * Takes the lines on screen now as already there: they are not passed on,
     * now or as they grow, until they leave the screen. For the first reading
     * after a consumer starts accepting lines, whose screen still shows what was
     * said before (before consent, or while paused).
     */
    baseline(entries: readonly CaptionEntry[]): void {
        this.shown.clear();
        this.ignored = new Set(entries.map((entry) => `${this.platform}:${entry.elementId}`));
    }

    /** Forgets what was shown: lines read after this are new lines. */
    reset(): void {
        this.shown.clear();
        this.ignored.clear();
    }
}

/** Where the captions are: not yet tried, on, or not to be had in this meeting. */
export type CaptionState = 'idle' | 'on' | 'unavailable';

const POLL_MS = 1000;
/** Attempts at turning captions on, and the wait between them. */
const TURN_ON_ATTEMPTS = 3;
const TURN_ON_RETRY_MS = 60_000;
/** Readings in a row without a caption area before captions count as turned off. */
const MISSING_READINGS_BEFORE_RETRY = 30;
const STYLE_ID = 'lma-hide-captions';
const MASK_ID = 'lma-caption-masks';
const SHOT_STYLE_ID = 'lma-caption-shot';
/** Pixels around the reply's words and the speaker's name in a line's picture. */
const SHOT_PAD_PX = 8;

export class CaptionReader {
    private readonly listeners = new Set<CaptionListener>();
    private readonly tracker: CaptionLineTracker;
    private page: Page | null = null;
    private timer: NodeJS.Timeout | null = null;
    private stateNow: CaptionState = 'idle';
    private attempts = 0;
    private lastAttemptAt = 0;
    private missing = 0;
    private inFlight = false;
    private baselined = false;
    private shownHolds = 0;
    private readonly lineElements = new Map<string, number>();
    /** The pictures of lines being taken, one after another (shootLine). */
    private shots: Promise<unknown> = Promise.resolve();
    /**
     * For each accepting consumer, the lines that were on screen when it
     * started accepting, which it is not given until they leave the screen;
     * null until the first reading after it started.
     */
    private readonly shownBefore = new Map<CaptionListener, Set<string> | null>();
    private readonly exclusive: <T>(work: () => Promise<T>) => Promise<T>;

    constructor(
        private readonly platform: CaptionPlatform,
        options: {
            isOwnName: (name: string) => boolean;
            /** Runs the turn-on clicks, e.g. under the Teams chat-pane lock. */
            exclusive?: <T>(work: () => Promise<T>) => Promise<T>;
        },
    ) {
        this.tracker = new CaptionLineTracker(platform.name, (raw) => platform.cleanName(raw), options.isOwnName);
        this.exclusive = options.exclusive ?? ((work) => work());
    }

    get state(): CaptionState {
        return this.stateNow;
    }

    get platformName(): CaptionPlatformName {
        return this.platform.name;
    }

    /** Registers a consumer; returns its removal. */
    addListener(listener: CaptionListener): () => void {
        this.listeners.add(listener);
        return () => this.listeners.delete(listener);
    }

    /**
     * Turns captions on, hides them from the picture, and starts reading. Called
     * once the VP is in the meeting. Never throws; a meeting without captions is
     * logged once and left as it is.
     */
    async start(page: Page): Promise<CaptionTurnOn> {
        this.page = page;
        const result = await this.tryTurnOn();
        if (!this.timer) {
            this.timer = setInterval(() => void this.tick(), POLL_MS);
            this.timer.unref?.();
            page.once('close', () => this.stop());
        }
        return result;
    }

    stop(): void {
        if (this.timer) clearInterval(this.timer);
        this.timer = null;
        this.tracker.reset();
        this.lineElements.clear();
        this.shownBefore.clear();
    }

    /** Where a line is on screen now, for a screenshot of it; null once it has gone. */
    async boxOf(key: string): Promise<{ x: number; y: number; width: number; height: number } | null> {
        const id = this.lineElements.get(key);
        if (id === undefined || !this.page || this.page.isClosed()) return null;
        return this.page.evaluate(captionBoxInPage, id).catch(() => null);
    }

    /**
     * A JPEG of one line as the platform shows it, with the captions shown for
     * the moment it takes: the speaker's name and the latest occurrence of
     * `words` in the line, every other word of the line inside the picture
     * blacked out. Null when the line has left the screen, the words are not
     * in it, or the picture could not be taken. Never throws.
     */
    shootLine(key: string, words: string, speaker: string): Promise<{ image: Buffer; capturedAt: string } | null> {
        // One picture at a time: each sets up, takes and clears the page's
        // masks and the line it shows, which another picture would disturb.
        // The line's element is looked up now, while it is on screen.
        const id = this.lineElements.get(key);
        const run = () => this.shootElement(id, words, speaker);
        const next = this.shots.then(run, run);
        this.shots = next.catch(() => null);
        return next;
    }

    private async shootElement(
        id: number | undefined,
        words: string,
        speaker: string,
    ): Promise<{ image: Buffer; capturedAt: string } | null> {
        const page = this.page;
        if (id === undefined || !page || page.isClosed()) return null;
        const roots = this.platform.rootSelectors;
        try {
            const box = await page
                .evaluate(captionReplyBoxInPage, { id, needle: words, name: speaker, pad: SHOT_PAD_PX })
                .catch(() => null);
            if (!box) return null;
            // The rest of the line blacked out, then only this line shown: the
            // rest of the caption area stays hidden from the picture throughout.
            await page.evaluate(captionMasksInPage, { id: MASK_ID, masks: box.masks, hide: true }).catch(() => undefined);
            try {
                const shown = await page
                    .evaluate(captionLineShownInPage, { id, roots, styleId: SHOT_STYLE_ID, show: true })
                    .catch(() => false);
                if (!shown) return null;
                const image = await page.screenshot({ type: 'jpeg', quality: 80, clip: box.clip, timeout: 5000 });
                return { image, capturedAt: new Date().toISOString() };
            } finally {
                await page
                    .evaluate(captionLineShownInPage, { id, roots, styleId: SHOT_STYLE_ID, show: false })
                    .catch(() => undefined);
                await page.evaluate(captionMasksInPage, { id: MASK_ID, masks: [], hide: false }).catch(() => undefined);
            }
        } catch (error) {
            log.warn(`[captions] could not take the picture of a caption line: ${String(error)}`);
            return null;
        }
    }

    /**
     * Shows the whole caption area in the picture while `work` runs, then hides
     * it again. Not used for consent evidence, which must show one line only
     * (shootLine); nothing in the VP calls it.
     */
    async whileShown<T>(work: () => Promise<T>): Promise<T> {
        this.shownHolds += 1;
        if (this.shownHolds === 1) await this.setHidden(false);
        try {
            return await work();
        } finally {
            this.shownHolds -= 1;
            if (this.shownHolds === 0) await this.setHidden(true);
        }
    }

    private async tryTurnOn(): Promise<CaptionTurnOn> {
        const page = this.page;
        if (!page || page.isClosed()) return 'failed';
        this.attempts += 1;
        this.lastAttemptAt = Date.now();
        // Hidden first, so the captions never reach the picture.
        await this.setHidden(true);
        const result = await this.exclusive(() => this.platform.turnOn(page, this.attempts)).catch((): CaptionTurnOn => 'failed');
        if (result === 'on' || result === 'already-on') {
            this.stateNow = 'on';
            this.missing = 0;
            log.info(`[captions] ${this.platform.name} captions are on (${result}); they are hidden from the picture`);
        } else {
            this.stateNow = this.attempts >= TURN_ON_ATTEMPTS ? 'unavailable' : 'idle';
            log.info(
                `[captions] ${this.platform.name} captions could not be turned on (${result}, attempt ${this.attempts} of ${TURN_ON_ATTEMPTS})` +
                    (this.stateNow === 'unavailable' ? '; speaker names come from the active-speaker signal only' : ''),
            );
        }
        return result;
    }

    private async setHidden(hidden: boolean): Promise<void> {
        const page = this.page;
        if (!page || page.isClosed()) return;
        await page
            .evaluate(
                ({ id, css, hide }) => {
                    let style = document.getElementById(id) as HTMLStyleElement | null;
                    if (!hide) {
                        style?.remove();
                        return;
                    }
                    if (!style) {
                        style = document.createElement('style');
                        style.id = id;
                        (document.head || document.documentElement).appendChild(style);
                    }
                    if (style.textContent !== css) style.textContent = css;
                },
                { id: STYLE_ID, css: this.platform.hideCss, hide: hidden && this.shownHolds === 0 },
            )
            .catch(() => undefined);
    }

    private accepting(): CaptionListener[] {
        return [...this.listeners].filter((listener) => {
            let wants = false;
            try {
                wants = listener.accepting();
            } catch {
                wants = false;
            }
            if (!wants) this.shownBefore.delete(listener);
            else if (!this.shownBefore.has(listener)) this.shownBefore.set(listener, null);
            return wants;
        });
    }

    private async tick(): Promise<void> {
        const page = this.page;
        if (this.inFlight || !page || page.isClosed() || this.stateNow === 'unavailable') return;
        const listeners = this.accepting();
        if (listeners.length === 0) {
            // Nothing is read while nobody wants lines, and nothing read before is kept.
            this.tracker.reset();
            this.lineElements.clear();
            this.baselined = false;
            return;
        }
        this.inFlight = true;
        try {
            if (this.stateNow === 'idle') {
                if (Date.now() - this.lastAttemptAt >= TURN_ON_RETRY_MS) await this.tryTurnOn();
                return;
            }
            const tree = await page
                .evaluate(snapshotCaptionsInPage, {
                    roots: this.platform.rootSelectors,
                    attributes: CAPTION_SNAPSHOT_ATTRIBUTES,
                    maxNodes: 600,
                    maxText: 2000,
                })
                .catch(() => null);
            if (tree === null) {
                this.missing += 1;
                if (this.missing >= MISSING_READINGS_BEFORE_RETRY && this.attempts < TURN_ON_ATTEMPTS) {
                    log.info(`[captions] the ${this.platform.name} caption area has been gone for ${this.missing} s; turning captions on again`);
                    this.stateNow = 'idle';
                    this.lastAttemptAt = 0;
                }
                return;
            }
            this.missing = 0;
            // A page reload drops the style; put it back.
            if (this.shownHolds === 0) await this.setHidden(true);
            const entries = this.platform.parse(tree);
            if (!this.baselined) {
                // What is on screen when lines start being wanted was said before
                // then; only what appears after this reading is passed on.
                this.baselined = true;
                this.tracker.baseline(entries);
            }
            const lines = this.tracker.update(entries, Date.now());
            this.lineElements.clear();
            for (const entry of entries) this.lineElements.set(`${this.platform.name}:${entry.elementId}`, entry.elementId);
            // A consumer that started accepting since the last reading is not
            // given what is on screen now; a line it skips is new again once it
            // has left the screen.
            const present = new Set(this.lineElements.keys());
            for (const [listener, before] of this.shownBefore) {
                if (before === null) this.shownBefore.set(listener, new Set(present));
                else for (const key of before) if (!present.has(key)) before.delete(key);
            }
            for (const line of lines) {
                for (const listener of listeners) {
                    if (this.shownBefore.get(listener)?.has(line.key)) continue;
                    try {
                        listener.onLine(line);
                    } catch (error) {
                        log.warn(`[captions] a caption consumer failed: ${String(error)}`);
                    }
                }
            }
        } finally {
            this.inFlight = false;
        }
    }
}

/** The meeting's reader, once a platform has started one. */
let current: CaptionReader | null = null;

export function setMeetingCaptionReader(reader: CaptionReader | null): void {
    current = reader;
}

export function meetingCaptionReader(): CaptionReader | null {
    return current;
}
