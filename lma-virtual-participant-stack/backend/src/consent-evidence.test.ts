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
import { captureMeetingPanels, consentEvidenceKey, revealText, toolbarPanels } from './consent-evidence.js';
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
    page.evaluate = async (_fn: unknown, arg: { needle: string; who: string; id: string }) => {
        events.push(`reveal ${arg.needle} from ${arg.who || '?'} id ${arg.id || '-'}`);
        return { html: '<div>LMA, I object</div>', foundBy: 'sender' };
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
    assert.deepEqual(events, ['show chat', 'reveal LMA, I object from Bo Chen id m-9', 'screenshot']);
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
