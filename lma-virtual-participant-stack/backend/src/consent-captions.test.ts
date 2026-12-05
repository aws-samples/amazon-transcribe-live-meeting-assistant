/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Spoken consent replies read from the meeting's live captions
 * (consent-captions.ts), and the picture of a caption line kept as a reply's
 * evidence (caption-platforms.ts captionReplyBoxInPage, caption-reader.ts
 * shootLine), on synthetic markup modelled on Google Meet's and Teams' caption
 * areas (caption-test-dom.ts). No real meeting's content is used.
 *
 * The consent flow's own handling of a caption reply (first signal wins, the
 * signals recorded, the image stored and checked) is in meeting-consent.test.ts.
 */
import { strict as assert } from 'node:assert';
import { describe, it } from 'node:test';
import {
    CAPTION_SNAPSHOT_ATTRIBUTES,
    CaptionPlatform,
    GOOGLE_MEET_CAPTIONS,
    TEAMS_CAPTIONS,
    captionLineShownInPage,
    captionMasksInPage,
    captionReplyBoxInPage,
    parseMeetCaptions,
    snapshotCaptionsInPage,
} from './caption-platforms.js';
import { CaptionLine, CaptionReader } from './caption-reader.js';
import { CHAR_WIDTH, ROW_HEIGHT, elementsOf, inPage } from './caption-test-dom.js';
import { CaptionReplyFlow, OPEN_CONSENT_SETTLE_MS, captionReplyListener, matchCaptionReplies } from './consent-captions.js';
import type { ConsentDecision } from './consent-matcher.js';
import type { CaptionShot } from './meeting-consent.js';
import { DEFAULT_CONSENT_SETTINGS } from './meeting-consent.js';
import { setLogLevel, setLogSink } from './logger.js';

const CONSENTS = DEFAULT_CONSENT_SETTINGS.consentPhrases;
const OBJECTIONS = DEFAULT_CONSENT_SETTINGS.objectionPhrases;
const read = (text: string) => matchCaptionReplies(text, CONSENTS, OBJECTIONS).map((m) => [m.decision, m.words, m.closed]);

// ─── The matching rules ──────────────────────────────────────────────────────

describe('a caption line read as a spoken reply', () => {
    it('reads a reply addressed to LMA, as the listening session reads one', () => {
        assert.deepEqual(read('LMA, I consent.'), [['consent', 'LMA, I consent.', true]]);
        assert.deepEqual(read('L M A, I agree.'), [['consent', 'L M A, I agree.', true]]);
        assert.deepEqual(read('LMA, I do not consent.'), [['objection', 'LMA, I do not consent.', true]]);
        assert.deepEqual(read('LMA, please stop recording now.'), [['objection', 'LMA, please stop recording now.', true]]);
    });

    it('does not read ordinary speech as a reply', () => {
        assert.deepEqual(read('I agree with the plan.'), [], 'not addressed to LMA');
        assert.deepEqual(read('I consent.'), [], 'a bare phrase said aloud is not a reply');
        assert.deepEqual(read('LMA, I agree with Ana that we should ship.'), [], 'talks about something');
        assert.deepEqual(read('We should ship the release on Thursday.'), []);
    });

    it('reads a reply in a long growing line by its sentence, keeping only that sentence', () => {
        const turn =
            'Thanks for joining, everyone, we have a lot to get through today and I want to start with the roadmap. ' +
            'Before that, LMA, I consent. Now, the roadmap for the next quarter has three parts that we need to agree.';
        assert.ok(turn.length > 200);
        assert.deepEqual(read(turn), [['consent', 'Before that, LMA, I consent.', true]]);
    });

    it('reads "LMA." and the phrase in the next sentence as one reply', () => {
        assert.deepEqual(read('Okay. LMA. I consent.'), [['consent', 'LMA. I consent.', true]]);
    });

    it('lists an objection and a later consent in one line in the order they were said', () => {
        assert.deepEqual(read('LMA, I object. Actually, sorry. LMA, I consent.'), [
            ['objection', 'LMA, I object.', true],
            ['consent', 'LMA, I consent.', true],
        ]);
        // Adjacent sentences, as Google Meet wrote one speaker's turn in a live meeting.
        assert.deepEqual(read('Lma, I object. Lma, I agree.'), [
            ['objection', 'Lma, I object.', true],
            ['consent', 'Lma, I agree.', true],
        ]);
        assert.deepEqual(read('LMA, I consent, but I do not consent to video.'), [['objection', 'LMA, I consent, but I do not consent to video.', true]]);
    });

    it('marks a reply whose sentence is still being said as open', () => {
        assert.deepEqual(read('LMA, I consent'), [['consent', 'LMA, I consent', false]]);
        assert.deepEqual(read('LMA, I consent. And'), [['consent', 'LMA, I consent.', true]]);
    });
});

// ─── The consumer ────────────────────────────────────────────────────────────

/** A stand-in for the consent flow: what it was handed, and whether it wants lines. */
function fakeFlow(wants = true) {
    const handed: Array<{ speaker: string; text: string; shoot?: () => Promise<CaptionShot | null> }> = [];
    const flow: CaptionReplyFlow & { wants: boolean } = {
        wants,
        get wantsCaptionReplies() {
            return this.wants;
        },
        settings: { consentPhrases: CONSENTS, objectionPhrases: OBJECTIONS },
        handleCaptionReply: (speaker, text, captureShot): ConsentDecision | null => {
            handed.push({ speaker, text, shoot: captureShot });
            return null;
        },
    };
    return { flow, handed };
}

const line = (key: string, speakerName: string, text: string, at = 1000): CaptionLine => ({
    key,
    speakerName,
    text,
    timestamp: at,
    firstSeenAt: at,
    platform: 'google-meet',
});

/** Timers run by hand. */
function manualTimers() {
    const pending: Array<{ fn: () => void; cancelled: boolean }> = [];
    return {
        after: (fn: () => void, ms: number) => {
            assert.equal(ms, OPEN_CONSENT_SETTLE_MS);
            const entry = { fn, cancelled: false };
            pending.push(entry);
            return () => {
                entry.cancelled = true;
            };
        },
        runAll: () => {
            for (const entry of pending.splice(0)) if (!entry.cancelled) entry.fn();
        },
    };
}

describe('the consent consumer of the caption reader', () => {
    it('hands on only the words of a reply and its speaker, never the rest of the line or other lines', () => {
        const { flow, handed } = fakeFlow();
        const listener = captionReplyListener(flow, async () => null);
        listener.onLine(line('m:1', 'Sam Lee', 'The dashboard numbers look better and faster now.'));
        listener.onLine(line('m:2', 'Dana Ruiz', 'Morning all, good to see you. LMA, I consent. So the agenda today'));
        assert.deepEqual(
            handed.map((h) => [h.speaker, h.text]),
            [['Dana Ruiz', 'LMA, I consent.']],
        );
    });

    it('hands on a reply once however much its line grows, and a later reply that decides otherwise', () => {
        const { flow, handed } = fakeFlow();
        const listener = captionReplyListener(flow, async () => null);
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I object.'));
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I object. Hold on'));
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I object. Hold on, let me check something.'));
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I object. Hold on, let me check something. Okay, LMA, I consent.'));
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I object. Hold on, let me check something. Okay, LMA, I consent. Thanks.'));
        assert.deepEqual(
            handed.map((h) => h.text),
            ['LMA, I object.', 'Okay, LMA, I consent.'],
        );
    });

    it('waits for a consent in an open sentence to settle, and drops it if the sentence becomes something else', () => {
        const timers = manualTimers();
        const { flow, handed } = fakeFlow();
        const listener = captionReplyListener(flow, async () => null, { after: timers.after });
        listener.onLine(line('m:1', 'Dana Ruiz', 'LMA, I consent'));
        assert.equal(handed.length, 0, 'not yet: the sentence may go on');
        listener.onLine(line('m:1', 'Dana Ruiz', 'LMA, I consent to the transcript only'));
        timers.runAll();
        assert.equal(handed.length, 0, 'the line changed, so the waiting consent was read again and is none');

        listener.onLine(line('m:2', 'Sam Lee', 'LMA, I agree'));
        timers.runAll();
        assert.deepEqual(handed.map((h) => [h.speaker, h.text]), [['Sam Lee', 'LMA, I agree']], 'unchanged for the settle time');
    });

    it('hands on an objection at once, even in an open sentence', () => {
        const { flow, handed } = fakeFlow();
        const listener = captionReplyListener(flow, async () => null, { after: () => assert.fail('no wait for an objection') });
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, stop recording'));
        assert.deepEqual(handed.map((h) => h.text), ['LMA, stop recording']);
    });

    it('accepts lines only while the flow wants them, and forgets every line when it stops', () => {
        const { flow, handed } = fakeFlow(false);
        const listener = captionReplyListener(flow, async () => null);
        assert.equal(listener.accepting(), false);
        flow.wants = true;
        assert.equal(listener.accepting(), true);
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I consent.'));
        flow.wants = false;
        listener.accepting();
        flow.wants = true;
        listener.onLine(line('m:1', 'Bo Chen', 'LMA, I consent.'));
        assert.equal(handed.length, 2, 'a line seen after the flow stopped wanting lines is read afresh');
    });

    it('gives the speaker the spelling the VP knows them by, and pictures the line under the name the captions show', async () => {
        const { flow, handed } = fakeFlow();
        const shots: string[][] = [];
        const listener = captionReplyListener(
            flow,
            async (key, words, speaker) => {
                shots.push([key, words, speaker]);
                return null;
            },
            { alignName: (name) => (name === 'dana ruiz' ? 'Dana Ruiz' : name) },
        );
        listener.onLine(line('m:7', 'dana ruiz', 'LMA, I consent.'));
        assert.equal(handed[0].speaker, 'Dana Ruiz');
        assert.equal(shots.length, 0, 'no picture is taken unless the flow asks for one');
        await handed[0].shoot?.();
        assert.deepEqual(shots, [['m:7', 'LMA, I consent.', 'dana ruiz']]);
    });

    it('logs nothing of what the captions say', () => {
        const logged: string[] = [];
        setLogLevel('debug');
        setLogSink((line) => logged.push(line));
        try {
            const { flow } = fakeFlow();
            const listener = captionReplyListener(flow, async () => null);
            listener.onLine(line('m:1', 'Sam Lee', 'Our revenue target is twelve million this quarter.'));
            listener.onLine(line('m:2', 'Dana Ruiz', 'LMA, I consent.'));
        } finally {
            setLogSink(null);
            setLogLevel(undefined);
        }
        assert.ok(!logged.some((l) => /revenue|twelve|I consent/i.test(l)), logged.join('\n'));
    });
});

// ─── The picture of a line ───────────────────────────────────────────────────

/** A Meet caption block, its name and text each a text node of their own (each on a row; see caption-test-dom.ts). */
const MEET_BLOCK = (text: string) => `
<div role="region" aria-label="Captions">
  <div class="nMcdL">
    <div class="adE6rb"><img src="data:,"><div class="KcIKyf"><span class="NWpY1d">Dana Ruiz</span></div></div>
    <div class="ygicle">${text}</div>
  </div>
</div>`;

const snapshot = (platform: CaptionPlatform) =>
    snapshotCaptionsInPage({ roots: platform.rootSelectors, attributes: CAPTION_SNAPSHOT_ATTRIBUTES, maxNodes: 600, maxText: 2000 });

describe('the picture of a caption line', () => {
    it('frames the speaker\'s name and the reply, and blacks out the rest of the line inside the frame', () => {
        const text = 'Morning all. LMA, I consent. Next item.';
        inPage(MEET_BLOCK(text), () => {
            const [entry] = parseMeetCaptions(snapshot(GOOGLE_MEET_CAPTIONS)!);
            assert.equal(entry.text, text);
            const box = captionReplyBoxInPage({ id: entry.elementId, needle: 'LMA, I consent.', name: 'Dana Ruiz', pad: 0 });
            assert.ok(box);
            // Row 0 is the name; row 1 the caption text.
            const start = text.indexOf('LMA');
            const end = start + 'LMA, I consent.'.length;
            assert.deepEqual(box.clip, { x: 0, y: 0, width: Math.max('Dana Ruiz'.length, end) * CHAR_WIDTH, height: ROW_HEIGHT + 20 });
            // Masked: the words before the reply on the text's row, and nothing of the reply or the name.
            // The words after it are outside the frame, so need no mask.
            assert.equal(box.masks.length, 1);
            const [mask] = box.masks;
            assert.equal(mask.y, ROW_HEIGHT - 1);
            assert.equal(mask.x + 1, 0);
            assert.equal(mask.x + mask.width - 1, start * CHAR_WIDTH, 'up to the reply, not into it');
        });
    });

    it('blacks out the speaker\'s earlier words between the name and the reply', () => {
        // Rows: 0 the name, 1 the earlier words, 2 the reply.
        inPage(MEET_BLOCK('Morning all, quick note first. <span>LMA, I consent.</span>'), () => {
            const [entry] = parseMeetCaptions(snapshot(GOOGLE_MEET_CAPTIONS)!);
            const box = captionReplyBoxInPage({ id: entry.elementId, needle: 'LMA, I consent.', name: 'Dana Ruiz', pad: 0 });
            assert.ok(box);
            assert.deepEqual([box.clip.y, box.clip.height], [0, 2 * ROW_HEIGHT + 20], 'from the name down to the reply');
            assert.equal(box.masks.length, 1);
            assert.equal(box.masks[0].y, ROW_HEIGHT - 1, 'the earlier words');
            assert.ok(box.masks[0].y + box.masks[0].height <= 2 * ROW_HEIGHT, 'and not the reply');
        });
    });

    it('finds the latest time the reply was said in the line, and nothing when it is not there', () => {
        const text = 'LMA, I consent. Wait. LMA, I consent.';
        inPage(MEET_BLOCK(text), () => {
            const [entry] = parseMeetCaptions(snapshot(GOOGLE_MEET_CAPTIONS)!);
            const box = captionReplyBoxInPage({ id: entry.elementId, needle: 'lma,  I CONSENT.', name: 'Dana Ruiz', pad: 0 });
            assert.ok(box);
            assert.equal(box.masks.length, 1, 'only the words before the latest reply');
            assert.equal(captionReplyBoxInPage({ id: entry.elementId, needle: 'LMA, I object.', name: 'Dana Ruiz', pad: 0 }), null);
            assert.equal(captionReplyBoxInPage({ id: 9999, needle: 'LMA, I consent.', name: 'Dana Ruiz', pad: 0 }), null);
        });
    });

    it('shows only the pictured line, keeping the rest of the caption area hidden', () => {
        inPage(MEET_BLOCK('LMA, I consent.'), (body, extras) => {
            const [entry] = parseMeetCaptions(snapshot(GOOGLE_MEET_CAPTIONS)!);
            const shown = captionLineShownInPage({ id: entry.elementId, roots: GOOGLE_MEET_CAPTIONS.rootSelectors, styleId: 's', show: true });
            assert.equal(shown, true);
            const marked = [...elementsOf(body)].filter((el) => el.getAttribute('data-lma-caption-shot') === '1');
            assert.equal(marked.length, 1, 'one line');
            assert.ok(extras.added.has('s'));
            captionLineShownInPage({ id: entry.elementId, roots: GOOGLE_MEET_CAPTIONS.rootSelectors, styleId: 's', show: false });
            assert.equal(extras.added.has('s'), false);
            assert.equal([...elementsOf(body)].filter((el) => el.getAttribute('data-lma-caption-shot')).length, 0);
            assert.equal(captionLineShownInPage({ id: 9999, roots: [], styleId: 's', show: true }), false, 'a line gone is not shown');
        });
    });

    it('puts the masks on the page while the picture is taken, and takes them off after', () => {
        inPage('<div></div>', (_body, extras) => {
            captionMasksInPage({ id: 'm', masks: [{ x: 1, y: 2, width: 3, height: 4 }], hide: true });
            assert.deepEqual(extras.added.get('m')?.boxes, [{ left: 1, top: 2, width: 3, height: 4 }]);
            captionMasksInPage({ id: 'm', masks: [], hide: false });
            assert.equal(extras.added.has('m'), false);
        });
    });
});

// ─── Through the reader, on synthetic markup ─────────────────────────────────

/** A page that answers the reader's in-page functions from the fixture, and records its screenshots. */
function fakePage(initialHtml: string) {
    let html = initialHtml;
    const calls: string[] = [];
    const page = {
        isClosed: () => false,
        once: () => undefined,
        evaluate: async (fn: unknown, arg: any) => {
            if (fn === snapshotCaptionsInPage) return inPage(html, () => snapshotCaptionsInPage(arg));
            if (fn === captionReplyBoxInPage) {
                calls.push('box');
                // Numbered by the snapshot just taken, as the page's own registry is.
                return inPage(html, () => {
                    snapshotCaptionsInPage({ roots: GOOGLE_MEET_CAPTIONS.rootSelectors, attributes: CAPTION_SNAPSHOT_ATTRIBUTES, maxNodes: 600, maxText: 2000 });
                    return captionReplyBoxInPage(arg);
                });
            }
            if (fn === captionLineShownInPage) {
                calls.push(arg.show ? `line:${arg.id}` : 'line:off');
                return true;
            }
            if (fn === captionMasksInPage) {
                calls.push(arg.hide ? `masks:${arg.masks.length}` : 'masks:off');
                return undefined;
            }
            calls.push(arg.hide ? 'hide' : 'show');
            return undefined;
        },
        screenshot: async (options: { clip?: unknown }) => {
            calls.push(`screenshot:${JSON.stringify(options.clip)}`);
            return Buffer.from('jpeg');
        },
    };
    return { page, calls, setHtml: (next: string) => void (html = next) };
}

describe('caption replies through the reader', () => {
    const stub = (base: CaptionPlatform): CaptionPlatform => ({ ...base, turnOn: async () => 'on' });

    it('hands a new reply line to the flow, and pictures it with the captions shown and the rest masked', async () => {
        const fake = fakePage(MEET_BLOCK('Hello everyone.'));
        const reader = new CaptionReader(stub(GOOGLE_MEET_CAPTIONS), { isOwnName: () => false });
        const { flow, handed } = fakeFlow();
        reader.addListener(captionReplyListener(flow, (key, words, speaker) => reader.shootLine(key, words, speaker)));
        await reader.start(fake.page as any);
        reader.stop();
        await (reader as any).tick();
        assert.equal(handed.length, 0, 'the line on screen when reading starts was said before');

        // A new block from the same speaker, after the first left the screen.
        fake.setHtml('<div role="region" aria-label="Captions"></div>');
        await (reader as any).tick();
        fake.setHtml(MEET_BLOCK('Sorry, I was muted. LMA, I consent.'));
        await (reader as any).tick();
        assert.deepEqual(handed.map((h) => [h.speaker, h.text]), [['Dana Ruiz', 'LMA, I consent.']]);

        fake.calls.length = 0;
        const shot = await handed[0].shoot?.();
        assert.ok(shot && shot.image.length > 0);
        assert.deepEqual(
            fake.calls.map((c) => c.replace(/:\{.*\}$/, '').replace(/^line:\d+$/, 'line:on')),
            ['box', 'masks:1', 'line:on', 'screenshot', 'line:off', 'masks:off'],
            'only the line is shown, for the picture only, and masked while it is taken; the caption area stays hidden',
        );
        assert.ok(!fake.calls.includes('show'), 'the hiding style is never taken off');
    });

    it('takes one picture of a line at a time, so two replies read together do not disturb each other', async () => {
        const fake = fakePage(MEET_BLOCK('Hello everyone.'));
        const reader = new CaptionReader(stub(GOOGLE_MEET_CAPTIONS), { isOwnName: () => false });
        reader.addListener({ accepting: () => true, onLine: () => undefined });
        await reader.start(fake.page as any);
        reader.stop();
        await (reader as any).tick();
        const [key] = [...(reader as any).lineElements.keys()];
        fake.calls.length = 0;
        const both = await Promise.all([reader.shootLine(key, 'Hello everyone.', 'Dana Ruiz'), reader.shootLine(key, 'Hello everyone.', 'Dana Ruiz')]);
        assert.ok(both.every((shot) => shot !== null));
        const steps = fake.calls.map((c) => c.replace(/:\{.*\}$/, '').replace(/^line:\d+$/, 'line:on'));
        const one = ['box', 'masks:0', 'line:on', 'screenshot', 'line:off', 'masks:off'];
        assert.deepEqual(steps, [...one, ...one]);
    });

    it('gives a consumer that starts accepting later only the lines that appear after its first reading', async () => {
        const fake = fakePage(TEAMS_LINES(['Ana Ruiz', 'We should ship on Thursday.']));
        const reader = new CaptionReader(stub(TEAMS_CAPTIONS), { isOwnName: () => false });
        const early: string[] = [];
        const late: string[] = [];
        let lateAccepting = false;
        reader.addListener({ accepting: () => true, onLine: (l) => early.push(l.text) });
        reader.addListener({ accepting: () => lateAccepting, onLine: (l) => late.push(l.text) });
        await reader.start(fake.page as any);
        reader.stop();
        await (reader as any).tick();
        fake.setHtml(TEAMS_LINES(['Ana Ruiz', 'We should ship on Thursday.'], ['Bo Chen', 'Before consent was given.']));
        await (reader as any).tick();
        // The late consumer starts accepting: what is on screen at its first reading was said before.
        lateAccepting = true;
        await (reader as any).tick();
        fake.setHtml(
            TEAMS_LINES(
                ['Ana Ruiz', 'We should ship on Thursday.'],
                ['Bo Chen', 'Before consent was given, and it grows.'],
                ['Cy Diaz', 'After it.'],
            ),
        );
        await (reader as any).tick();
        assert.deepEqual(early, ['Before consent was given.', 'Before consent was given, and it grows.', 'After it.']);
        assert.deepEqual(late, ['After it.'], 'not the line that was on screen when it started, even as it grows');
    });
});

/** Teams caption lines, oldest first, in the caption area. */
const TEAMS_LINES = (...lines: Array<[string, string]>) =>
    '<div data-tid="closed-caption-v2-window-wrapper">' +
    lines
        .map(([author, text]) => `<div class="l"><span data-tid="author">${author}</span><span data-tid="closed-caption-text">${text}</span></div>`)
        .join('') +
    '</div>';
