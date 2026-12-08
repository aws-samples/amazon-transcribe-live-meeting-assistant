/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reading the participant list from the Zoom browser join's participants pane
 * and the Zoom Meeting SDK's attendee list (zoom-participants-pane.ts).
 *
 * The fixture DOM below is shaped like the Zoom web client's participants
 * pane AS ASSUMED, not as measured (one live meeting showed every row marked
 * as waiting and no title; see the wrapper tests): `.participants-section-container` around
 * the list, a `.participants-header__title` reading "Participants (N)", and
 * one `.participants-li` row per participant holding
 * `.participants-item__display-name` and `.participants-item__name-label`
 * ("(Host, me)"). Those class names, the title's wording, the waiting-room
 * container and the SDK's attendee fields need confirming in a live Zoom
 * meeting (see docs/meeting-consent.md#who-is-present); the integration test
 * integ-tests/test_vp_zoom_participant_list.py is the live check.
 */
import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { ConsentRoster, UNIDENTIFIED_PARTICIPANT } from './consent-roster.js';
import { AsyncLock } from './teams-chat-pane.js';
import {
    parseZoomParticipants,
    PEOPLE_READ_INTERVAL_MS,
    readZoomParticipantsInPage,
    stripZoomRoleBadges,
    ZOOM_PARTICIPANTS_SELECTORS,
    ZoomParticipantsDom,
    ZoomParticipantsPane,
    ZoomParticipantsPaneIo,
    zoomSdkAttendeeNames,
} from './zoom-participants-pane.js';

const OWN = ['LMA (Ana Silva)'];

// ---- a fake DOM with just enough of querySelector for these selectors ----

class FakeElement {
    parentElement: FakeElement | null = null;

    readonly children: FakeElement[] = [];

    private ownText = '';

    constructor(
        readonly classes: string[],
        children: Array<FakeElement | string> = [],
    ) {
        for (const child of children) {
            if (typeof child === 'string') this.ownText += child;
            else {
                child.parentElement = this;
                this.children.push(child);
            }
        }
    }

    getAttribute(name: string): string | null {
        return name === 'class' ? this.classes.join(' ') : null;
    }

    get textContent(): string {
        return this.ownText + this.children.map((c) => c.textContent).join('');
    }

    /** `.a`, `[class*="a"]`, or a comma list of them. */
    matches(selector: string): boolean {
        return selector.split(',').some((part) => {
            const s = part.trim();
            const contains = s.match(/^\[class\*="([^"]+)"\]$/);
            if (contains) return this.classes.some((c) => c.includes(contains[1]));
            if (/^\.[\w-]+$/.test(s)) return this.classes.includes(s.slice(1));
            throw new Error(`fake DOM: unsupported selector ${s}`);
        });
    }

    querySelectorAll(selector: string): FakeElement[] {
        const out: FakeElement[] = [];
        const walk = (node: FakeElement): void => {
            for (const child of node.children) {
                if (child.matches(selector)) out.push(child);
                walk(child);
            }
        };
        walk(this);
        return out;
    }

    querySelector(selector: string): FakeElement | null {
        return this.querySelectorAll(selector)[0] ?? null;
    }

    closest(selector: string): FakeElement | null {
        for (let node: FakeElement | null = this; node; node = node.parentElement) if (node.matches(selector)) return node;
        return null;
    }
}

const el = (cls: string, ...children: Array<FakeElement | string>): FakeElement => new FakeElement(cls ? cls.split(' ') : [], children);

/** One participant row, as assumed. */
const row = (name: string, label = ''): FakeElement =>
    el(
        'participants-li',
        el('participants-item__item-layout', el('participants-item__display-name', name), ...(label ? [el('participants-item__name-label', label)] : [])),
    );

/** The participants pane, as assumed. */
const zoomPane = (title: string | null, ...rows: FakeElement[]): FakeElement =>
    el('participants-section-container', ...(title === null ? [] : [el('participants-header__title', title)]), el('participants-ul', ...rows));

function inPage(body: FakeElement | null): ZoomParticipantsDom {
    const g = globalThis as any;
    const root = el('body', ...(body ? [body] : []));
    g.document = { querySelector: (s: string) => root.querySelector(s), querySelectorAll: (s: string) => root.querySelectorAll(s) };
    try {
        return readZoomParticipantsInPage(ZOOM_PARTICIPANTS_SELECTORS);
    } finally {
        delete g.document;
    }
}

// ---- reading the pane ----

test('the in-page reader takes each row with its badge and the title, from the fixture DOM', () => {
    const dom = inPage(zoomPane('Participants (3)', row('LMA (Ana Silva)', '(me)'), row('Strahan, Bob', '(Host)'), row('Test browser')));
    assert.deepEqual(dom, {
        found: true,
        title: 'Participants (3)',
        rows: [
            { name: 'LMA (Ana Silva)', label: '(me)', waiting: false },
            { name: 'Strahan, Bob', label: '(Host)', waiting: false },
            { name: 'Test browser', label: '', waiting: false },
        ],
    });
    assert.deepEqual(parseZoomParticipants(dom, OWN), { ok: true, count: 3, names: ['Strahan, Bob', 'Test browser'], rows: 3 });
});

test('no pane on screen reads as not found', () => {
    assert.deepEqual(inPage(null), { found: false, title: null, rows: [] });
    assert.deepEqual(parseZoomParticipants(inPage(null)), { ok: false, why: 'no participants list on screen' });
});

test('a waiting-room class around the whole list does not take the attendees out of the meeting', () => {
    // What a live Zoom web client's pane read as: both rows, the VP's included,
    // marked as in the waiting room, and no title. The wrapper is how that
    // reading is explained (inferred from the log, not seen in the markup).
    const dom = inPage(
        el(
            'participants-waiting-room-wrapper',
            zoomPane(null, row('LMA - strahanr@example.com(Me)'), row('Bob Example(Host)')),
        ),
    );
    assert.equal(dom.rows.length, 2);
    assert.ok(dom.rows.every((r) => r.waiting && r.waitingClass === 'participants-waiting-room-wrapper'));
    assert.deepEqual(parseZoomParticipants(dom, ['LMA - strahanr@example.com']), {
        ok: true,
        count: null,
        names: ['Bob Example'],
        rows: 2,
    });
});

test('inside such a wrapper, attendees in a real waiting-room section are still not listed', () => {
    const dom = inPage(
        el(
            'participants-waiting-room-wrapper',
            el(
                'participants-section-container',
                el('waiting-room-list-container', row('Waiting Wendy')),
                el('participants-ul', row('LMA - strahanr@example.com(Me)'), row('Bob Example(Host)')),
            ),
        ),
    );
    assert.deepEqual(parseZoomParticipants(dom, ['LMA - strahanr@example.com']), {
        ok: true,
        count: null,
        names: ['Bob Example'],
        rows: 2,
    });
});

test('attendees in the waiting room are not listed as present', () => {
    const body = el(
        'participants-section-container',
        el('participants-header__title', 'Participants (2)'),
        el('waiting-room-list-container', row('Waiting Wendy')),
        el('participants-ul', row('LMA (Ana Silva)', '(me)'), row('Strahan, Bob', '(Host)')),
    );
    const dom = inPage(body);
    assert.equal(dom.rows.find((r) => r.name === 'Waiting Wendy')?.waiting, true);
    assert.deepEqual(parseZoomParticipants(dom, OWN), { ok: true, count: 2, names: ['Strahan, Bob'], rows: 2 });
});

test('role badges are taken off a name, and a parenthesis that is not a role stays', () => {
    assert.deepEqual(stripZoomRoleBadges('Ana Silva (Host, me)'), { name: 'Ana Silva', roles: ['host', 'me'] });
    assert.deepEqual(stripZoomRoleBadges('Bob  (Co-host)'), { name: 'Bob', roles: ['co-host'] });
    assert.deepEqual(stripZoomRoleBadges('Carol (Guest) (Interpreter)'), { name: 'Carol', roles: ['interpreter', 'guest'] });
    assert.deepEqual(stripZoomRoleBadges('Dan (Sales)'), { name: 'Dan (Sales)', roles: [] });
    assert.deepEqual(stripZoomRoleBadges('Eve (Host, Sales)'), { name: 'Eve (Host, Sales)', roles: [] });
});

test('a badge in the name element or in its own element is not part of the name, and "me" marks the VP', () => {
    const dom: ZoomParticipantsDom = {
        found: true,
        title: 'Participants (4)',
        rows: [
            { name: 'Some other name (me)', label: '', waiting: false },
            { name: 'Strahan, Bob (Host)', label: '', waiting: false },
            { name: 'Carol', label: '(Co-host, Guest)', waiting: false },
            { name: 'Dan (Sales)', label: '(Guest)', waiting: false },
        ],
    };
    assert.deepEqual(parseZoomParticipants(dom, OWN), { ok: true, count: 4, names: ['Strahan, Bob', 'Carol', 'Dan (Sales)'], rows: 4 });
});

test('the VP is left out by its own names even without a "me" badge', () => {
    const dom = inPage(zoomPane('Participants (2)', row('LMA (Ana Silva)'), row('Bob')));
    assert.deepEqual(parseZoomParticipants(dom, OWN), { ok: true, count: 2, names: ['Bob'], rows: 2 });
});

test('a pane in another shape gives no names', () => {
    assert.deepEqual(parseZoomParticipants(inPage(zoomPane('Teilnehmer (2)', row('Bob'))), OWN), { ok: false, why: 'a title other than "Participants (N)"' });
    assert.deepEqual(parseZoomParticipants(inPage(zoomPane('Participants (3)')), OWN), { ok: false, why: 'no participant rows' });
    assert.deepEqual(parseZoomParticipants(inPage(zoomPane('Participants (1)', row('Bob'), row('Carol'))), OWN), {
        ok: false,
        why: 'more rows than the title counts',
    });
});

test('a pane with no title is read, and the toolbar count decides whether it is complete', () => {
    assert.deepEqual(parseZoomParticipants(inPage(zoomPane(null, row('Bob'))), OWN), { ok: true, count: null, names: ['Bob'], rows: 1 });
});

test('a virtualised list with fewer rows drawn than the count leaves the rest unidentified, not guessed', () => {
    // 6 in the meeting (VP included), 3 rows drawn.
    const reading = parseZoomParticipants(inPage(zoomPane('Participants (6)', row('LMA (Ana Silva)', '(me)'), row('Bob'), row('Carol'))), OWN);
    assert.deepEqual(reading, { ok: true, count: 6, names: ['Bob', 'Carol'], rows: 3 });
    const roster = new ConsentRoster(OWN, () => 1000);
    roster.noteCount(6, false);
    roster.noteRoster(reading.ok ? reading.names : null);
    const present = roster.present(true);
    assert.deepEqual(present.slice(0, 2), ['Bob', 'Carol']);
    assert.equal(present.filter((n) => n.startsWith(UNIDENTIFIED_PARTICIPANT)).length, 3);
});

test('a complete list is everybody present, with no unidentified seats', () => {
    const reading = parseZoomParticipants(inPage(zoomPane('Participants (3)', row('LMA (Ana Silva)', '(me)'), row('Bob', '(Host)'), row('Carol'))), OWN);
    const roster = new ConsentRoster(OWN, () => 1000);
    roster.noteCount(3, false);
    roster.noteRoster(reading.ok ? reading.names : null);
    assert.deepEqual(roster.present(true), ['Bob', 'Carol']);
});

// ---- the Meeting SDK's attendee list ----

test('the SDK attendee list gives the other attendees, the VP and those on hold left out', () => {
    const list = [
        { userId: 16778240, userName: 'LMA (Ana Silva)' },
        { userId: 16779264, userName: 'Bob', isHost: true },
        { userId: 16780288, displayName: 'Carol' },
        { userId: 16781312, userName: 'Wendy', isHold: true },
        { userId: 16782336, userName: '  ' },
        null,
    ];
    assert.deepEqual(zoomSdkAttendeeNames(list, '16778240'), ['Bob', 'Carol']);
    // Left out by name too, when the VP's own id is not known.
    assert.deepEqual(zoomSdkAttendeeNames(list, null, OWN), ['Bob', 'Carol']);
    assert.equal(zoomSdkAttendeeNames(null, null), null);
    assert.equal(zoomSdkAttendeeNames([], null), null);
    assert.equal(zoomSdkAttendeeNames({ attendeesList: [] }, null), null);
});

// ---- the reader: throttle, lock, fallback and the chat afterwards ----

interface FakeState {
    button: boolean;
    open: boolean;
    chat: boolean;
    /** The chat is gone once the pane has been opened, and openChat does not bring it back. */
    paneTakesChat: boolean;
    chatComesBack: boolean;
    dom: ZoomParticipantsDom;
    opens: number;
    closes: number;
    chatOpens: number;
}

function fakeIo(overrides: Partial<FakeState> = {}): { io: ZoomParticipantsPaneIo; state: FakeState } {
    const state: FakeState = {
        button: true,
        open: false,
        chat: true,
        paneTakesChat: false,
        chatComesBack: true,
        dom: inPage(zoomPane('Participants (3)', row('LMA (Ana Silva)', '(me)'), row('Bob', '(Host)'), row('Carol'))),
        opens: 0,
        closes: 0,
        chatOpens: 0,
        ...overrides,
    };
    const io: ZoomParticipantsPaneIo = {
        listVisible: async () => state.open,
        clickOpen: async () => {
            if (!state.button) return false;
            state.opens += 1;
            state.open = true;
            if (state.paneTakesChat) state.chat = false;
            return true;
        },
        clickClose: async () => {
            state.closes += 1;
            state.open = false;
            return true;
        },
        read: async () => (state.open ? state.dom : null),
        chatVisible: async () => state.chat,
        openChat: async () => {
            state.chatOpens += 1;
            if (state.chatComesBack) state.chat = true;
            return state.chat;
        },
        active: () => true,
        ownNames: () => OWN,
    };
    return { io, state };
}

const quietLog = () => {
    const lines: string[] = [];
    const push = (...args: unknown[]) => {
        lines.push(args.map(String).join(' '));
    };
    return { log: { info: push, warn: push, always: push }, lines };
};

function reader(io: ZoomParticipantsPaneIo, lock = new AsyncLock(), clock = { now: 0 }) {
    const { log, lines } = quietLog();
    const pane = new ZoomParticipantsPane(io, lock, log, { clock: () => clock.now, wait: async () => {}, waitMs: 1000 });
    return { pane, lines, clock, lock };
}

test('a reading opens the pane, reads it and closes it again, leaving the chat as it was', async () => {
    const { io, state } = fakeIo();
    const { pane } = reader(io);
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    assert.equal(state.opens, 1);
    assert.equal(state.closes, 1);
    assert.equal(state.open, false);
    assert.equal(state.chatOpens, 0, 'the chat was on screen, so it is not clicked');
    assert.equal(pane.paneOpen, false);
});

test('the pane is opened at most once a minute; the last list answers in between', async () => {
    const { io, state } = fakeIo();
    const { pane, clock } = reader(io);
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    clock.now = PEOPLE_READ_INTERVAL_MS - 1;
    state.dom = inPage(zoomPane('Participants (2)', row('Bob')));
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol'], 'the cached list');
    assert.equal(state.opens, 1);
    clock.now = PEOPLE_READ_INTERVAL_MS;
    assert.deepEqual(await pane.readRoster(), ['Bob']);
    assert.equal(state.opens, 2);
});

test('the pane is never opened while a post or a screenshot holds the chat lock', async () => {
    const { io, state } = fakeIo();
    const lock = new AsyncLock();
    const { pane } = reader(io, lock);
    const release = await lock.acquire();
    assert.equal(await pane.readRoster(), null, 'no list read yet, so none to answer');
    assert.equal(state.opens, 0);
    release();
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol'], 'and it is read on the next request once the lock is free');
    assert.equal(state.opens, 1);
    // While busy again later, the last list answers and nothing is clicked.
    const again = await lock.acquire();
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    assert.equal(state.opens, 1);
    again();
});

test('no participants button falls back (null) and is tried again a minute later', async () => {
    const { io, state } = fakeIo({ button: false });
    const { pane, clock, lines } = reader(io);
    assert.equal(await pane.readRoster(), null);
    assert.ok(lines.some((l) => l.includes('no participants button')));
    state.button = true;
    clock.now = 30_000;
    assert.equal(await pane.readRoster(), null, 'not retried within the minute');
    assert.equal(state.opens, 0);
    clock.now = PEOPLE_READ_INTERVAL_MS;
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
});

test('a pane in another shape falls back, is logged once by shape and never by name, and the pane is closed', async () => {
    const { io, state } = fakeIo({ dom: inPage(zoomPane('Teilnehmer (3)', row('Secret Name'))) });
    const { pane, clock, lines } = reader(io);
    assert.equal(await pane.readRoster(), null);
    clock.now = PEOPLE_READ_INTERVAL_MS;
    assert.equal(await pane.readRoster(), null);
    assert.equal(state.closes, 2);
    assert.equal(lines.filter((l) => l.includes('not in the shape this VP reads')).length, 1);
    assert.ok(lines.every((l) => !l.includes('Secret Name')), 'no participant name is logged');
});

test('a successful reading logs counts, never names', async () => {
    const { io } = fakeIo();
    const { pane, lines } = reader(io);
    await pane.readRoster();
    assert.ok(lines.some((l) => l.includes('3 row(s) drawn of 3 in the meeting') && l.includes('2 other name(s)')));
    assert.ok(lines.every((l) => !l.includes('Bob') && !l.includes('Carol')));
});

test('when the chat is gone after the pane closes it is reopened once, and the pane stays in use', async () => {
    const { io, state } = fakeIo({ paneTakesChat: true, chatComesBack: true });
    const { pane, clock } = reader(io);
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    assert.equal(state.chatOpens, 1);
    assert.equal(state.chat, true);
    assert.equal(pane.guard.disabled, false);
    clock.now = PEOPLE_READ_INTERVAL_MS;
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    assert.equal(state.opens, 2);
});

test('when the chat cannot be brought back the pane is not opened again in the meeting', async () => {
    const { io, state } = fakeIo({ paneTakesChat: true, chatComesBack: false });
    const { pane, clock, lines } = reader(io);
    assert.equal(await pane.readRoster(), null, 'the list read is not used once the pane is given up');
    assert.equal(pane.guard.disabled, true);
    assert.ok(lines.some((l) => l.includes('not opened again in this meeting')));
    clock.now = 10 * PEOPLE_READ_INTERVAL_MS;
    assert.equal(await pane.readRoster(), null);
    assert.equal(state.opens, 1);
});

test('a chat that was not on screen before the pane opened does not stop the pane being used', async () => {
    // Zoom closes the chat itself during a screen share; the chat panel keeper reopens it.
    const { io, state } = fakeIo({ chat: false, chatComesBack: false });
    const { pane } = reader(io);
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    assert.equal(state.chatOpens, 1, 'one attempt to open it');
    assert.equal(pane.guard.disabled, false);
});

test('a pane already on screen is read but not closed by the reader', async () => {
    const { io, state } = fakeIo({ open: true });
    const { pane } = reader(io);
    assert.deepEqual(await pane.readRoster(), ['Bob', 'Carol']);
    assert.equal(state.opens, 0);
    assert.equal(state.closes, 0);
});

test('nothing is opened once the meeting is over', async () => {
    const { io, state } = fakeIo();
    io.active = () => false;
    const { pane } = reader(io);
    assert.equal(await pane.readRoster(), null);
    assert.equal(state.opens, 0);
});

// ---- the wiring, read from the sources ----

const source = (name: string): string => readFileSync(new URL(`./${name}`, import.meta.url).pathname.replace('/dist/', '/src/'), 'utf8');

test('the Zoom browser join reads the list from the pane and serialises posts and screenshots with it', () => {
    const zoom = source('zoom.ts');
    assert.match(zoom, /readRoster: \(\) => participantsPane\.readRoster\(\),/);
    assert.match(zoom, /return await this\.chatLock\.run\(\(\) => this\.sendMessagesNow\(page, messages\)\);/);
    assert.match(zoom, /screenshots: \(focus\) => this\.chatLock\.run\(\(\) => captureMeetingPanels\(page, evidencePanels, focus\)\),/);
    assert.match(zoom, /if \(!pauseChatKeeper\(\) && panelKeeper\.shouldReopen\(/, 'the chat panel keeper stands aside while the pane is open');
    assert.match(zoom, /pauseChatKeeper = \(\) => participantsPane\.paneOpen;/);
});

test('the Zoom SDK join reads the list from the SDK attendee list', () => {
    assert.match(source('zoom-sdk.ts'), /readRoster: async \(\) => \{/);
    assert.match(source('zoom-sdk-server.ts'), /ZoomMtg\.getAttendeeslist\(\{/);
});
