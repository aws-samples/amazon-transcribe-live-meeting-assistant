/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Consent evidence screenshots (consent-evidence.ts): where they are stored,
 * and the chat / participant list / restore sequence, against a fake page.
 */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import type { Page } from 'playwright-core';
import { captureMeetingPanels, chooseReply, consentEvidenceKey, containsWholeName, messageLevel, revealText, toolbarPanels } from './consent-evidence.js';
import { MEET_PEOPLE_BUTTON_BY_NAME, MEET_SELECTORS } from './google-meet-page.js';

test('evidence keys are under the folder the consent resolver accepts for the meeting', () => {
    const key = consentEvidenceKey('Weekly sync: Q3/plan-2026', Date.parse('2026-11-02T10:01:30.123Z'), 'chat', 'abc123');
    assert.equal(key, 'lma-consent-evidence/Weekly_sync__Q3_plan_2026/2026-11-02T10-01-30-123Z-chat-abc123.jpg');
    assert.ok(key.length <= 256);
});

interface FakeElement {
    visible: boolean;
    onClick?: () => void;
}

function fakePage(elements: Record<string, FakeElement>, events: string[]): Page {
    const page = {
        isClosed: () => false,
        screenshot: async () => {
            events.push('screenshot');
            return Buffer.from('jpeg');
        },
        $: async (selector: string) => {
            const element = elements[selector];
            if (!element) return null;
            return {
                isVisible: async () => element.visible,
                click: async () => {
                    events.push(`click ${selector}`);
                    element.onClick?.();
                },
            };
        },
    };
    return page as unknown as Page;
}

test('the chat is shot, then the participant list is opened, shot, closed, and the chat reopened', async () => {
    const events: string[] = [];
    const list: FakeElement = { visible: false };
    const page = fakePage(
        {
            '.list': list,
            '#open': { visible: true, onClick: () => (list.visible = true) },
            '#close': { visible: true, onClick: () => (list.visible = false) },
        },
        events,
    );
    const shots = await captureMeetingPanels(
        page,
        toolbarPanels(page, {
            listVisible: ['.list'],
            open: ['#missing', '#open'],
            close: ['#close'],
            reopenChat: async () => {
                events.push('reopen chat');
            },
        }),
    );
    assert.deepEqual(
        shots.map((shot) => shot.view),
        ['chat', 'participants'],
    );
    assert.deepEqual(events, ['screenshot', 'click #open', 'screenshot', 'click #close', 'reopen chat']);
});

test('a participant list already open is shot without clicking anything, and left open', async () => {
    const events: string[] = [];
    const page = fakePage({ '.list': { visible: true }, '#close': { visible: true } }, events);
    const shots = await captureMeetingPanels(page, toolbarPanels(page, { listVisible: ['.list'], open: ['#open'], close: ['#close'] }));
    assert.equal(shots.length, 2);
    assert.deepEqual(events, ['screenshot', 'screenshot']);
});

test('where the chat and the list are on screen together, one screenshot is taken', async () => {
    const events: string[] = [];
    const shots = await captureMeetingPanels(fakePage({}, events), { bothVisible: true });
    assert.deepEqual(
        shots.map((shot) => shot.view),
        ['meeting'],
    );
});

test('a list that cannot be opened leaves just the chat, and a failing screenshot is skipped', async () => {
    const events: string[] = [];
    const page = fakePage({}, events);
    const shots = await captureMeetingPanels(page, toolbarPanels(page, { listVisible: ['.list'], open: ['#open'], close: [] }));
    assert.deepEqual(
        shots.map((shot) => shot.view),
        ['chat'],
    );
    const broken = {
        isClosed: () => false,
        screenshot: async () => {
            throw new Error('target closed');
        },
    } as unknown as Page;
    assert.deepEqual(await captureMeetingPanels(broken), []);
});

test('a list button that opens nothing visible gives no participant screenshot, and is closed again', async () => {
    const events: string[] = [];
    const page = fakePage({ '#open': { visible: true }, '#close': { visible: true } }, events);
    const shots = await captureMeetingPanels(page, toolbarPanels(page, { listVisible: ['.list'], open: ['#open'], close: ['#close'] }));
    assert.deepEqual(
        shots.map((shot) => shot.view),
        ['chat'],
    );
    assert.deepEqual(events, ['screenshot', 'click #open', 'click #close']);
});

test("Meet's People control, found only by its accessible name, opens the list for its screenshot", async () => {
    // The current Meet page: no labelled People button, only the role="button"
    // control named "People", and the list confirmed by its aria-label.
    const events: string[] = [];
    const list: FakeElement = { visible: false };
    const page = fakePage(
        {
            [MEET_PEOPLE_BUTTON_BY_NAME]: { visible: true, onClick: () => (list.visible = !list.visible) },
            '[role="list"][aria-label="Participants" i]': list,
        },
        events,
    );
    const shots = await captureMeetingPanels(
        page,
        toolbarPanels(page, {
            listVisible: [...MEET_SELECTORS.peopleList],
            open: [...MEET_SELECTORS.peopleButton],
            close: [],
        }),
    );
    assert.deepEqual(
        shots.map((shot) => shot.view),
        ['chat', 'participants'],
    );
    assert.equal(events[1], `click ${MEET_PEOPLE_BUTTON_BY_NAME}`);
});

test('the chat is opened and the reply scrolled into view before the chat screenshot', async () => {
    const events: string[] = [];
    const page = fakePage({}, events) as unknown as Record<string, unknown>;
    // The page's two calls: the candidates (or the message by its id), then the one chosen.
    page.evaluate = async (_fn: unknown, arg: Record<string, unknown>) => {
        if ('needle' in arg) {
            events.push(`reveal ${String(arg.needle)} id ${String(arg.id) || '-'}`);
            return {
                candidates: [
                    { key: '0', texts: ['lma, i object', 'cy diaz lma, i object'] },
                    { key: '1', texts: ['lma, i object', 'bo chen lma, i object'] },
                ],
            };
        }
        events.push(`pick ${String(arg.key)} level ${String(arg.level)}`);
        return { html: '<div>LMA, I object</div>', foundBy: arg.foundBy };
    };
    const shots = await captureMeetingPanels(
        page as unknown as Page,
        {
            showChat: async () => {
                events.push('show chat');
                return true;
            },
        },
        { replyText: '  LMA,\n I object ', replySender: 'Bo Chen', replyMessageId: 'm-9' },
    );
    assert.deepEqual(
        shots.map((shot) => shot.view),
        ['chat'],
    );
    assert.deepEqual(events, ['show chat', 'reveal LMA, I object id m-9', 'pick 1 level 1', 'screenshot']);
    assert.deepEqual(shots[0].reply, { html: '<div>LMA, I object</div>', foundBy: 'sender' }, 'the message element goes with the chat image');
});

test('the reply is looked for in the chat root the handler gives, and a failure still takes the screenshot', async () => {
    const events: string[] = [];
    const frame = {
        evaluate: async () => {
            events.push('reveal in frame');
            throw new Error('frame detached');
        },
    };
    const shots = await captureMeetingPanels(
        fakePage({}, events),
        {
            chatRoot: frame as never,
            showChat: async () => {
                throw new Error('no chat button');
            },
        },
        { replyText: 'I object' },
    );
    assert.equal(shots.length, 1);
    assert.deepEqual(events, ['reveal in frame', 'screenshot']);
    assert.equal(await revealText(frame as never, '   '), false, 'nothing to look for');
});

test('the reply scrolled into view is the latest element holding its words', async () => {
    // A minimal DOM, as the function runs it in the page.
    const scrolled: string[] = [];
    const element = (id: string) => ({ id, scrollIntoView: () => scrolled.push(id) });
    const nodes = [
        { textContent: 'Reply "LMA, I object" to object.', parentElement: element('notice') },
        { textContent: 'lma,   I OBJECT', parentElement: element('reply') },
        { textContent: 'Bo Chen objected.', parentElement: element('ack') },
        // The notice posted again after the reply: long, so the reply still wins.
        {
            textContent:
                'Ana Silva would like to record and transcribe this meeting with Live Meeting Assistant. ' +
                'Reply "LMA, I consent" to agree or "LMA, I object" to object.',
            parentElement: element('notice again'),
        },
    ];
    const globals = globalThis as Record<string, unknown>;
    const saved = { document: globals.document, NodeFilter: globals.NodeFilter };
    let at = 0;
    globals.NodeFilter = { SHOW_TEXT: 4 };
    globals.document = { body: {}, createTreeWalker: () => ({ nextNode: () => nodes[at++] ?? null }) };
    try {
        const root = { evaluate: async (fn: (needle: string) => boolean, needle: string) => fn(needle) };
        assert.equal(await revealText(root as never, 'LMA, I object'), true);
        assert.deepEqual(scrolled, ['reply']);
    } finally {
        globals.document = saved.document;
        globals.NodeFilter = saved.NodeFilter;
    }
});

test("one panel only: a reply's image is the chat alone, and the grant's is the participant list alone", async () => {
    const events: string[] = [];
    const list: FakeElement = { visible: false };
    const page = fakePage(
        {
            '.list': list,
            '#open': { visible: true, onClick: () => (list.visible = true) },
            '#close': { visible: true, onClick: () => (list.visible = false) },
        },
        events,
    );
    const panels = toolbarPanels(page, { listVisible: ['.list'], open: ['#open'], close: ['#close'] });
    const chat = await captureMeetingPanels(page, panels, { only: 'chat' });
    assert.deepEqual(chat.map((shot) => shot.view), ['chat']);
    const listOnly = await captureMeetingPanels(page, panels, { only: 'participants' });
    assert.deepEqual(listOnly.map((shot) => shot.view), ['participants']);
});


// ─── Which element is the reply sought ───────────────────────────────────────

/** A chat of messages, each a text element inside a message holding the sender's name, inside one list. */
function chatCandidates(messages: Array<[string, string]>, words = 'I consent'): { key: string; texts: string[] }[] {
    const list = messages.map(([sender, text]) => `${sender} ${text}`).join(' ').toLowerCase();
    return messages
        .map(([sender, text], index) => ({ index, sender, text }))
        .filter((m) => m.text.toLowerCase().includes(words.toLowerCase()))
        .map((m) => ({
            key: String(m.index),
            // The text element, its message (sender and words), the chat list, the panel.
            texts: [m.text.toLowerCase(), `${m.sender} ${m.text}`.toLowerCase(), list, `chat ${list}`],
        }));
}

test("two identical replies from different senders: the sought sender's own message is chosen", () => {
    const candidates = chatCandidates([
        ['Bo Chen', 'I consent'],
        ['Cy Diaz', 'I consent'],
    ]);
    // Cy's message is later, and the chat list holds "Bo Chen" too; the walk
    // stops at the list, which holds the words twice.
    assert.deepEqual(chooseReply(candidates, 'I consent', 'Bo Chen'), { key: '0', level: 1, foundBy: 'sender' });
    assert.deepEqual(chooseReply(candidates, 'I consent', 'Cy Diaz'), { key: '1', level: 1, foundBy: 'sender' });
});

test('a short name matches only as whole words', () => {
    assert.equal(containsWholeName('bob i consent', 'bo'), false);
    assert.equal(containsWholeName('bo i consent', 'bo'), true);
    assert.equal(containsWholeName('maría garcía: i consent', 'maría garcía'), true);
    assert.equal(containsWholeName('josémaría i consent', 'maría'), false);
    const candidates = chatCandidates([
        ['Bob', 'I consent'],
        ['Al', 'I consent'],
    ]);
    assert.deepEqual(chooseReply(candidates, 'I consent', 'Bo'), { key: '1', level: 2, foundBy: 'text' });
});

test('without the sender the latest reply is chosen, two levels out', () => {
    const candidates = chatCandidates([
        ['Bo Chen', 'I consent'],
        ['Cy Diaz', 'I consent'],
    ]);
    assert.deepEqual(chooseReply(candidates, 'I consent', null), { key: '1', level: 2, foundBy: 'text' });
    assert.equal(chooseReply([], 'I consent', 'Bo Chen'), null);
    assert.deepEqual(messageLevel(['i consent'], 'i consent', 'bo chen'), { level: 0, named: false });
});
