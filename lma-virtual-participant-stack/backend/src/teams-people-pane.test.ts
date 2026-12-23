/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reading the participant list from the Teams People pane
 * (teams-people-pane.ts): the parser over the rows the page script returns,
 * in the shape measured in live meetings, and the safeguard that stops the
 * People pane being opened once the chat does not come back after it. The
 * clicks themselves need a live meeting.
 */
import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import {
    parsePeopleTree,
    PEOPLE_READ_INTERVAL_MS,
    PEOPLE_TREE_WAIT_MS,
    peopleCloseVerdict,
    PeoplePaneGuard,
    PeopleTreeRow,
    PEOPLE_SETTLE_MAX_OPEN_MS,
    PEOPLE_SETTLE_MIN_OPEN_MS,
    PEOPLE_SETTLE_STABLE_MS,
    readSettledPeopleTree,
    TEAMS_PEOPLE_BUTTON_SELECTORS,
    TEAMS_PEOPLE_TREE_SELECTOR,
} from './teams-people-pane.js';

const header = (text: string): PeopleTreeRow => ({ level: 1, text, name: null });
const person = (name: string | null, text = name ?? ''): PeopleTreeRow => ({ level: 2, text, name });

const OWN = ['LMA (Ana Silva)', 'Claude probe 14'];

test('the selectors are the ones measured in live meetings', () => {
    assert.equal(TEAMS_PEOPLE_TREE_SELECTOR, '[role="tree"][data-tid="calling-roster-attendees"]');
    assert.deepEqual(TEAMS_PEOPLE_BUTTON_SELECTORS, ['#roster-button', '[data-tid="roster-button"]', 'button[aria-label*="People" i]']);
    assert.ok(PEOPLE_TREE_WAIT_MS <= 3000);
    assert.ok(PEOPLE_READ_INTERVAL_MS >= 60_000, 'at most about once a minute');
});

test('the names under "In this meeting (N)" are read, with N, and the VP left out', () => {
    // As measured with three people in the meeting.
    const rows = [
        header('In this meeting (3)'),
        person('Claude probe 14'),
        person('Strahan, Bob', 'Strahan, Bob Organizer'),
        person('Test browser'),
    ];
    assert.deepEqual(parsePeopleTree(rows, OWN), { ok: true, count: 3, names: ['Strahan, Bob', 'Test browser'] });
});

test("a participant's role badge is not part of the name", () => {
    // The page script takes the name from span[title], outside the badge; the row's text has the badge.
    const reading = parsePeopleTree([header('In this meeting (2)'), person('Strahan, Bob', 'Strahan, Bob Organizer')], OWN);
    assert.deepEqual(reading, { ok: true, count: 2, names: ['Strahan, Bob'] });
});

test('a participant row with no name gives no name, so the list is shorter than the count', () => {
    const reading = parsePeopleTree([header('In this meeting (3)'), person(null, 'Someone'), person('Test browser')], OWN);
    assert.deepEqual(reading, { ok: true, count: 3, names: ['Test browser'] });
});

test('whitespace in a name is tidied, and a long name is cut', () => {
    const reading = parsePeopleTree([header('  In this meeting   (2) '), person(`  Strahan,\n  Bob  `)], OWN);
    assert.deepEqual(reading, { ok: true, count: 2, names: ['Strahan, Bob'] });
    const long = parsePeopleTree([header('In this meeting (2)'), person('x'.repeat(300))]);
    assert.ok(long.ok && long.names[0].length === 100);
});

test('a list in another shape gives no names', () => {
    assert.equal(parsePeopleTree([]).ok, false, 'empty');
    assert.equal(parsePeopleTree([person('Strahan, Bob')]).ok, false, 'no section header');
    assert.equal(parsePeopleTree([header('In this meeting (3)'), person('Bo'), header('Waiting in lobby (1)'), person('Cy')]).ok, false, 'another section');
    assert.equal(parsePeopleTree([header('Presenters (2)'), person('Bo')]).ok, false);
    assert.equal(parsePeopleTree([header('In this meeting (2)'), person('Bo'), header('In this meeting (1)'), person('Cy')]).ok, false, 'two sections');
    assert.equal(parsePeopleTree([header('In this meeting (0)')]).ok, false, 'a count that does not include the VP');
    assert.equal(parsePeopleTree([header('In this meeting')]).ok, false, 'no count');
});

test('a name before the section header, or at another level, is not read', () => {
    const reading = parsePeopleTree([{ level: 3, text: 'x', name: 'Nested' }, header('In this meeting (2)'), person('Bo'), { level: 0, text: '', name: 'Zero' }]);
    assert.deepEqual(reading, { ok: true, count: 2, names: ['Bo'] });
});

// ─── The safeguard ──────────────────────────────────────────────────────────

test('after the People pane closes, a chat still there needs nothing', () => {
    assert.equal(peopleCloseVerdict({ composeVisible: true, chatTurnedOff: false }, false), 'chat-open');
    assert.equal(peopleCloseVerdict({ composeVisible: true, chatTurnedOff: false }, true), 'chat-open');
});

test('a chat Teams has turned off is not blamed on the People pane', () => {
    assert.equal(peopleCloseVerdict({ composeVisible: false, chatTurnedOff: true }, false), 'chat-turned-off');
    assert.equal(peopleCloseVerdict({ composeVisible: false, chatTurnedOff: true }, true), 'chat-turned-off');
});

test('a chat gone after the People pane is tried once, then the People pane is given up', () => {
    assert.equal(peopleCloseVerdict({ composeVisible: false, chatTurnedOff: false }, false), 'recover');
    assert.equal(peopleCloseVerdict({ composeVisible: false, chatTurnedOff: false }, true), 'give-up');
});

test('the People pane is read at most once a minute; the last list answers in between', () => {
    let now = 0;
    const guard = new PeoplePaneGuard(() => now);
    assert.equal(guard.next(), 'read');
    guard.noteRead(['Bo']);
    now += 10_000;
    assert.equal(guard.next(), 'cached');
    assert.deepEqual(guard.cached, ['Bo']);
    now += PEOPLE_READ_INTERVAL_MS;
    assert.equal(guard.next(), 'read');
    guard.noteRead(null);
    assert.equal(guard.cached, null, 'a reading that gave nothing is not answered with an older list');
    now += 1000;
    assert.equal(guard.next(), 'cached', 'a reading that gave nothing is not retried at once');
});

test('once disabled, the People pane is never opened again and no list is answered', () => {
    let now = 0;
    const guard = new PeoplePaneGuard(() => now);
    guard.noteRead(['Bo']);
    guard.disable();
    assert.equal(guard.disabled, true);
    assert.equal(guard.next(), 'off');
    assert.equal(guard.cached, null);
    now += 10 * PEOPLE_READ_INTERVAL_MS;
    assert.equal(guard.next(), 'off');
    guard.noteRead(['Cy']);
    assert.equal(guard.next(), 'off');
    assert.equal(guard.cached, null);
});

test('teams.ts leaves out the name the VP joined Teams under, as well as the configured one', () => {
    const source = readFileSync(new URL('../src/teams.ts', import.meta.url), 'utf8');
    assert.match(source, /private ownPeopleNames\(\): string\[\] \{\s*return \[details\.lmaIdentity, details\.scribeIdentity, details\.scribeName, sanitizeTeamsDisplayName\(details\.scribeIdentity\)\];/);
    // Both readings of the pane leave them out.
    assert.match(source, /const ownNames = this\.ownPeopleNames\(\);/);
    assert.match(source, /parsePeopleTree\(settled\.rows, this\.ownPeopleNames\(\)\)/);
});

test('teams.ts treats a chat lost after the People pane like a chat turned off', () => {
    const source = readFileSync(new URL('../src/teams.ts', import.meta.url), 'utf8');
    assert.match(source, /this\.peopleGuard\.disable\(\);[\s\S]{0,700}this\.chatTurnedOff = true;\s+void meetingConsent\.noteChatTurnedOff\(\);\s+void meetingConsent\.noteParticipantListLost\(\);/);
});

/**
 * A fake pane whose list is `lists[k]` from `at[k]` ms after it opened, read on
 * a fake clock that the settle loop's sleeps advance.
 */
const fakePane = (timeline: Array<{ at: number; rows: PeopleTreeRow[] | null }>) => {
    let now = 0;
    let reads = 0;
    return {
        clock: () => now,
        sleep: async (ms: number) => {
            now += ms;
        },
        read: async () => {
            reads += 1;
            let current = timeline[0].rows;
            for (const step of timeline) if (now >= step.at) current = step.rows;
            return current;
        },
        reads: () => reads,
    };
};

const twoInMeeting = [header('In this meeting (2)'), person('LMA Bot'), person('Ana')];
const vpAlone = [header('In this meeting (1)'), person('LMA Bot')];

test('a list that changes soon after the pane opens is read as it is after the change', async () => {
    // The old list is shown on opening; the departure arrives 1.5 s later.
    const pane = fakePane([
        { at: 0, rows: twoInMeeting },
        { at: 1500, rows: vpAlone },
    ]);
    const settled = await readSettledPeopleTree(pane.read, { clock: pane.clock, sleep: pane.sleep });
    assert.deepEqual(settled.rows, vpAlone);
    assert.equal(settled.changed, true);
    const reading = parsePeopleTree(settled.rows!, ['LMA Bot']);
    assert.deepEqual(reading, { ok: true, count: 1, names: [] });
});

test('a list that does not change is kept open for the minimum time, then read', async () => {
    const pane = fakePane([{ at: 0, rows: twoInMeeting }]);
    const settled = await readSettledPeopleTree(pane.read, { clock: pane.clock, sleep: pane.sleep });
    assert.deepEqual(settled.rows, twoInMeeting);
    assert.equal(settled.changed, false);
    assert.ok(settled.openMs >= PEOPLE_SETTLE_MIN_OPEN_MS, `open ${settled.openMs} ms`);
    assert.ok(settled.openMs < PEOPLE_SETTLE_MAX_OPEN_MS, `open ${settled.openMs} ms`);
    assert.ok(pane.reads() > 1);
});

test('a change late in the wait is waited out until the list has stayed the same', async () => {
    const lateAt = PEOPLE_SETTLE_MIN_OPEN_MS - 500;
    const pane = fakePane([
        { at: 0, rows: twoInMeeting },
        { at: lateAt, rows: vpAlone },
    ]);
    const settled = await readSettledPeopleTree(pane.read, { clock: pane.clock, sleep: pane.sleep });
    assert.deepEqual(settled.rows, vpAlone);
    assert.ok(settled.openMs >= lateAt + PEOPLE_SETTLE_STABLE_MS, `open ${settled.openMs} ms`);
});

test('a list that keeps changing is read for no longer than the maximum', async () => {
    const timeline = Array.from({ length: 40 }, (_, k) => ({
        at: k * 500,
        rows: k % 2 === 0 ? twoInMeeting : vpAlone,
    }));
    const pane = fakePane(timeline);
    const settled = await readSettledPeopleTree(pane.read, { clock: pane.clock, sleep: pane.sleep });
    assert.ok(settled.openMs <= PEOPLE_SETTLE_MAX_OPEN_MS + 500, `open ${settled.openMs} ms`);
    assert.notEqual(settled.rows, null);
});

test('a list that goes away keeps the last list read; none read at all gives none', async () => {
    const gone = fakePane([
        { at: 0, rows: twoInMeeting },
        { at: 1000, rows: null },
    ]);
    const settled = await readSettledPeopleTree(gone.read, { clock: gone.clock, sleep: gone.sleep });
    assert.deepEqual(settled.rows, twoInMeeting);
    const never = fakePane([{ at: 0, rows: null }]);
    const none = await readSettledPeopleTree(never.read, { clock: never.clock, sleep: never.sleep });
    assert.equal(none.rows, null);
    assert.equal(never.reads(), 1);
});

test('the VP reads the People pane, and takes its participant-list screenshot, from the settled list', () => {
    const source = readFileSync(new URL('../src/teams.ts', import.meta.url), 'utf8');
    const roster = source.slice(source.indexOf('private async readPeopleRoster'), source.indexOf('/** The toolbar DOM has been logged'));
    assert.match(roster, /settled = await readSettledPeopleTree\(\(\) => this\.readPeopleRows\(page\)\);\s*rows = settled\.rows;/);
    const shot = source.slice(source.indexOf('showParticipants: async'), source.indexOf('restore: async'));
    assert.match(shot, /this\.notePeopleSettled\(await readSettledPeopleTree\(\(\) => this\.readPeopleRows\(page\)\)\);\s*return true;/);
});

test('a People pane given up on leaves no count from it for the watchdog', () => {
    const source = readFileSync(new URL('../src/teams.ts', import.meta.url), 'utf8');
    assert.match(source, /if \(verdict === 'give-up'\) \{\s*this\.peopleGuard\.disable\(\);[\s\S]{0,200}this\.lastPeopleCount = null;/);
});
