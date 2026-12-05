/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Google Meet handler's page knowledge, tested without a browser: meeting
 * code and link parsing, the readings of Meet's screens and controls, and the
 * exits each screen maps to. What these cannot show is that Meet's live page
 * still matches the selectors and phrases; google-meet-page.ts marks each of
 * those as an assumption to verify in a live meeting.
 */
import { strict as assert } from 'node:assert';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import {
    MEET_IN_PAGE_SELECTORS,
    MEET_SCREEN_PHRASES,
    MEET_SELECTORS,
    chooseMeetSpeaker,
    classifyMeetScreenText,
    cleanMeetParticipantName,
    isMeetRefusalRedirect,
    isOwnMeetName,
    meetIndicatorSpeaking,
    meetPresentationShown,
    meetPeopleCountWithoutPresentations,
    meetSoleOtherParticipant,
    meetTileSpeaking,
    normalizeMeetText,
    parseGoogleMeetMeeting,
    parseMeetParticipantCount,
    isMeetPeopleCountText,
    MEET_PEOPLE_BUTTON_BY_NAME,
    MEET_PEOPLE_COUNT_TEXT,
    pickMeetActiveSpeaker,
    senderFromMeetGroupHeader,
    timeFromMeetGroupHeader,
    MEET_GUEST_CHOICE_MARK,
    MEET_GUEST_CHOICE_TEXT,
    findMeetGuestChoiceInPage,
    isMeetGuestChoiceLabel,
} from './google-meet-page.js';
import { isOwnMeetMessage, meetInMeetingExit, meetPreJoinExit } from './google-meet.js';
import { details } from './details.js';
import { noteSentChat } from './meeting-chat.js';

// ---------------------------------------------------------------- codes and links

/**
 * The table every implementation of the Meet code rule runs (the create form,
 * the invitation parser, the SDK and the meeting assistant's tools too), found
 * by walking up from this file so it resolves from dist/ as well as src/.
 */
function sharedMeetCases(): Array<{ input: string | null; code: string | null }> {
    let dir = dirname(fileURLToPath(import.meta.url));
    for (;;) {
        const candidate = join(dir, 'test-fixtures', 'google-meet-inputs.json');
        if (existsSync(candidate)) return JSON.parse(readFileSync(candidate, 'utf8')).cases;
        const parent = dirname(dir);
        assert.notEqual(parent, dir, 'test-fixtures/google-meet-inputs.json not found above this file');
        dir = parent;
    }
}

test('each shared Meet input is reduced to its code, or refused, as the table says', () => {
    const cases = sharedMeetCases();
    assert.ok(cases.length > 20, 'the shared table was read');
    for (const { input, code } of cases) {
        const parsed = parseGoogleMeetMeeting(input);
        if (code === null) {
            assert.equal(parsed, null, String(input));
        } else {
            assert.deepEqual(parsed, { code, url: `https://meet.google.com/${code}?hl=en` }, String(input));
        }
    }
});

test('undefined is refused like an empty value', () => {
    assert.equal(parseGoogleMeetMeeting(undefined), null);
});

test('the refusal redirect is recognised, and nothing else is', () => {
    assert.equal(isMeetRefusalRedirect('https://workspace.google.com/products/meet/'), true);
    assert.equal(isMeetRefusalRedirect('https://workspace.google.com/products/meet'), true);
    assert.equal(isMeetRefusalRedirect('https://workspace.google.com/products/meetings/'), false);
    assert.equal(isMeetRefusalRedirect('https://meet.google.com/abc-defg-hij'), false);
    assert.equal(isMeetRefusalRedirect('about:blank'), false);
    assert.equal(isMeetRefusalRedirect(''), false);
});

// ---------------------------------------------------------------- screens

test("the refusal page as observed live reads as 'refused'", () => {
    // The text of the page a not-signed-in browser on an EC2 host was shown.
    const page = [
        "You can’t join this video call",
        'Return to home screen',
        'Submit feedback',
        'Your meeting is safe',
        'No one can join a meeting unless invited or admitted by the host',
        'Returning to home screen 58',
    ].join('\n');
    assert.equal(classifyMeetScreenText(page)?.screen, 'refused');
    assert.deepEqual(meetPreJoinExit('refused'), { reason: 'never-joined', trigger: 'pre-join:meet-refused' });
});

test('a declined request is told apart from a refusal it shares a heading with', () => {
    const page = "You can't join this call\nSomeone in the call denied your request to join\nReturn to home screen";
    assert.equal(classifyMeetScreenText(page)?.screen, 'denied');
});

test('each screen is recognised by each of its phrases, typographic apostrophes included', () => {
    for (const [screen, phrases] of Object.entries(MEET_SCREEN_PHRASES)) {
        for (const phrase of phrases) {
            const typeset = phrase.replace(/'/g, '’').replace(/^./, (c) => c.toUpperCase());
            const found = classifyMeetScreenText(`Header\n${typeset}\nFooter`);
            // A phrase may belong to a more specific screen checked first; it
            // must never fall through to nothing.
            assert.ok(found, `"${phrase}" was not recognised`);
            if (screen !== 'refused') assert.equal(found.screen, screen, `"${phrase}"`);
        }
    }
});

test('ordinary pre-join and in-meeting text is no screen at all', () => {
    for (const text of [
        "What's your name?\nAsk to join\nOther ways to join",
        'Ready to join?\nNo one else is here\nJoin now\nPresent',
        'Alice Smith\nBob Jones\nLeave call',
        '',
    ]) {
        assert.equal(classifyMeetScreenText(text), null, text);
    }
});

test('the waiting screen does not end the join', () => {
    const found = classifyMeetScreenText("Asking to be let in…\nYou'll join the call when someone lets you in");
    assert.equal(found?.screen, 'waiting');
    assert.equal(meetPreJoinExit('waiting'), null);
});

test('normalizeMeetText folds apostrophes and whitespace', () => {
    assert.equal(normalizeMeetText("  You  CAN’T\n join "), "you can't join");
});

// ---------------------------------------------------------------- exits

test('every pre-join exit is never-joined, with a pre-join trigger', () => {
    for (const screen of Object.keys(MEET_SCREEN_PHRASES) as Array<keyof typeof MEET_SCREEN_PHRASES>) {
        const exit = meetPreJoinExit(screen);
        if (screen === 'waiting') continue;
        assert.ok(exit, screen);
        assert.equal(exit.reason, 'never-joined', screen);
        assert.match(exit.trigger ?? '', /^pre-join:/, screen);
    }
    assert.equal(meetPreJoinExit(null), null);
    assert.deepEqual(meetPreJoinExit('no-response'), { reason: 'never-joined', trigger: 'pre-join:not-admitted' });
});

test('in-meeting screens map to the reasons the other platforms use', () => {
    assert.deepEqual(meetInMeetingExit('removed'), { reason: 'removed-from-meeting', trigger: 'meet-removed-screen' });
    assert.deepEqual(meetInMeetingExit('ended'), { reason: 'host-ended', trigger: 'meet-ended-screen' });
    assert.deepEqual(meetInMeetingExit('left'), { reason: 'page-closed', trigger: 'meet-left-screen' });
    assert.equal(meetInMeetingExit('waiting'), null);
    assert.equal(meetInMeetingExit(null), null);
});

// ---------------------------------------------------------------- count, names, senders

test('the participant count is read from the People button', () => {
    assert.equal(parseMeetParticipantCount('people 3'), 3);
    assert.equal(parseMeetParticipantCount('people', 'People - 12 participants'), 12);
    assert.equal(parseMeetParticipantCount(' 1 '), 1);
});

test("the count is read from the current page's unlabelled People control", () => {
    // Measured in a live meeting (2026-11-25): a role="button" div, no aria-label,
    // whose text is "People" and the count, VP included.
    assert.equal(isMeetPeopleCountText('People5'), true);
    assert.equal(isMeetPeopleCountText(' People  12 '), true);
    assert.equal(parseMeetParticipantCount('People5', ''), 5);
    for (const text of ['People', 'Chat with everyone', 'More options for People 5', 'People 5 6', '', null]) {
        assert.equal(isMeetPeopleCountText(text), false, String(text));
    }
});

test('the People panel opener matches the unlabelled People control by its name', () => {
    // The current control names itself through aria-labelledby with a hidden
    // "People" span and renders only the count, so a rendered-text match finds
    // nothing. The opener goes by its accessible name.
    const sels: readonly string[] = MEET_SELECTORS.peopleButton;
    assert.ok(sels.includes(MEET_PEOPLE_BUTTON_BY_NAME), 'matched by accessible name');
    assert.equal(sels.some((sel) => /:text-(matches|is)\(|:has-text\(/.test(sel)), false, 'no text match');
    // The labelled buttons of earlier releases are still tried first.
    assert.equal(sels[0], 'button[aria-label^="People" i]');
    // The pattern the selector carries: "People" exactly, so a control that
    // only mentions people is not taken for it.
    const pattern = /^role=button\[name=\/(.+)\/i\]$/.exec(MEET_PEOPLE_BUTTON_BY_NAME);
    assert.ok(pattern, MEET_PEOPLE_BUTTON_BY_NAME);
    const name = new RegExp(pattern[1], 'i');
    for (const accepted of ['People', 'people']) assert.equal(name.test(accepted), true, accepted);
    for (const refused of ['Add people', 'People 3', 'Show everyone']) assert.equal(name.test(refused), false, refused);
});

test('an unreadable or ambiguous count is null, never a guess', () => {
    for (const [text, label] of [
        [null, null],
        ['people', 'People'],
        ['0', null],
        ['people 3 of 4', null],
    ] as Array<[string | null, string | null]>) {
        assert.equal(parseMeetParticipantCount(text, label), null, `${text} / ${label}`);
    }
});

test("Meet's decorations are stripped from a participant name", () => {
    assert.equal(cleanMeetParticipantName('Alice Smith (You)'), 'Alice Smith');
    assert.equal(cleanMeetParticipantName('Alice Smith (Presentation)'), 'Alice Smith');
    assert.equal(cleanMeetParticipantName('Alice Smith is presenting'), 'Alice Smith');
    assert.equal(cleanMeetParticipantName('  Alice   Smith '), 'Alice Smith');
    assert.equal(cleanMeetParticipantName(''), null);
    assert.equal(cleanMeetParticipantName('(You)'), null);
});

test('a presentation is shown only when a tile is marked as one', () => {
    assert.equal(meetPresentationShown(['Alice Smith (Presentation)']), true);
    assert.equal(meetPresentationShown(['Pin Alice Smith (Presentation) to your main screen']), true);
    assert.equal(meetPresentationShown(['Alice  Smith\nis presenting']), true);
    assert.equal(meetPresentationShown(['Presenting']), true);
    assert.equal(meetPresentationShown(['Alice Smith', 'Bob (You)', 'mic_off', null, '']), false);
    assert.equal(meetPresentationShown(['Representing Sales', 'Presentation Skills Coach']), false);
    assert.equal(meetPresentationShown([]), false);
});

test('the text of an icon in a tile is not taken for a participant name', () => {
    assert.equal(cleanMeetParticipantName('visual_effects'), null);
    assert.equal(cleanMeetParticipantName('mic_off'), null);
    assert.equal(cleanMeetParticipantName('bob'), 'bob');
    assert.equal(cleanMeetParticipantName('Mary_Ann'), 'Mary_Ann');
});

test('a chat group header gives its sender', () => {
    assert.equal(senderFromMeetGroupHeader('Alice Smith 10:32 AM'), 'Alice Smith');
    assert.equal(senderFromMeetGroupHeader('Alice Smith 14:05'), 'Alice Smith');
    assert.equal(senderFromMeetGroupHeader('You 10:32 AM'), 'You');
    assert.equal(senderFromMeetGroupHeader('Alice Smith'), 'Alice Smith');
});

test('a header spanning two groups gives no sender, rather than the wrong one', () => {
    // A group selector that matched the whole list would put every header in
    // one text; crediting the first name would misattribute every message.
    assert.equal(senderFromMeetGroupHeader('Alice Smith 10:32 AM Bob Jones 10:33 AM'), null);
    assert.equal(senderFromMeetGroupHeader(''), null);
    assert.equal(senderFromMeetGroupHeader(null), null);
    assert.equal(senderFromMeetGroupHeader('10:32 AM'), null);
});

test("the VP's own name is matched whole, not as a prefix or substring", () => {
    const ids = [details.scribeIdentity, 'LMA'];
    assert.equal(isOwnMeetName('You', ids), true);
    assert.equal(isOwnMeetName('LMA', ids), true);
    assert.equal(isOwnMeetName(details.scribeIdentity, ids), true);
    assert.equal(isOwnMeetName(`${details.scribeIdentity} (You)`, ids), true);
    for (const other of ['ALMA GARCIA', 'LMA Smith', 'Youssef Ahmed', 'You Jin Park', null]) {
        assert.equal(isOwnMeetName(other, ids), false, String(other));
    }
});

test("the VP's own messages are recognised by text when no sender is read", () => {
    assert.equal(isOwnMeetMessage(details.introMessages[0]), true);
    assert.equal(isOwnMeetMessage(`  ${details.startMessages[0]} `), true);
    assert.equal(isOwnMeetMessage('LMA leave'), false);
    assert.equal(isOwnMeetMessage(''), false);
});

test('a message the VP posted is recognised by text when no sender is read', () => {
    const posted = 'Pinned for this meeting only: the agenda is in the shared folder';
    assert.equal(isOwnMeetMessage(posted), false);
    noteSentChat([posted]);
    assert.equal(isOwnMeetMessage(posted), true);
    assert.equal(isOwnMeetMessage('the agenda moved'), false);
});

// ---------------------------------------------------------------- active speaker

test('the speaking tile is reported, never the VP itself', () => {
    const ids = ['LMA (bob)', 'LMA'];
    assert.equal(
        pickMeetActiveSpeaker(
            [
                { name: 'LMA (bob)', speaking: true },
                { name: 'Alice', speaking: false },
                { name: 'Bob', speaking: true },
            ],
            ids,
            null,
        ),
        'Bob',
    );
    assert.equal(pickMeetActiveSpeaker([{ name: 'Alice', speaking: false }], ids, 'Alice'), null);
    assert.equal(pickMeetActiveSpeaker([{ name: null, speaking: true }], ids, null), null);
});

test('overlapping speech keeps the current speaker while they are still heard', () => {
    const tiles = [
        { name: 'Alice', speaking: true },
        { name: 'Bob', speaking: true },
        { name: 'Carol', speaking: false },
    ];
    assert.equal(pickMeetActiveSpeaker(tiles, [], 'Bob'), 'Bob');
    assert.equal(pickMeetActiveSpeaker(tiles, [], 'Carol'), 'Alice');
});

test('an indicator that lights every tile reports nobody', () => {
    const tiles = ['Alice', 'Bob', 'Carol'].map((name) => ({ name, speaking: true }));
    assert.equal(pickMeetActiveSpeaker(tiles, [], null), null);
});

test('a participant shown in two tiles counts once', () => {
    const tiles = [
        { name: 'Alice', speaking: true },
        { name: 'Alice (Presentation)', speaking: false },
        { name: 'Bob', speaking: false },
    ];
    assert.equal(pickMeetActiveSpeaker(tiles, [], null), 'Alice');
});

// ---------------------------------------------------------------- selector guards

const allSelectors = (): string[] => [
    ...Object.values(MEET_SELECTORS).flat(),
    ...Object.values(MEET_IN_PAGE_SELECTORS).flatMap((v) => (Array.isArray(v) ? v : [v])),
];

const balanced = (selector: string, open: string, close: string): boolean => {
    let depth = 0;
    for (const ch of selector) {
        if (ch === open) depth += 1;
        if (ch === close) depth -= 1;
        if (depth < 0) return false;
    }
    return depth === 0;
};

test('every Meet selector is well formed', () => {
    const selectors = allSelectors();
    assert.ok(selectors.length > 25, `only ${selectors.length} selectors found`);
    for (const selector of selectors) {
        assert.ok(selector.trim().length > 0, 'an empty selector');
        assert.ok(!selector.includes('>>>'), `"${selector}" uses the removed >>> combinator`);
        assert.ok(!/,\s*,|^\s*,|,\s*$/.test(selector), `"${selector}" has an empty alternative`);
        assert.ok(balanced(selector, '[', ']'), `"${selector}" has unbalanced [ ]`);
        assert.ok(balanced(selector, '(', ')'), `"${selector}" has unbalanced ( )`);
        assert.equal((selector.match(/"/g) ?? []).length % 2, 0, `"${selector}" has an odd number of quotes`);
    }
});

test('selectors run inside the page are plain CSS', () => {
    // document.querySelector throws on Playwright's own pseudo-classes, and a
    // throw inside page.evaluate reads as "not in the meeting" on every poll.
    for (const value of Object.values(MEET_IN_PAGE_SELECTORS)) {
        for (const selector of Array.isArray(value) ? value : [value]) {
            assert.ok(!/:has-text\(|:contains\(|^role=|^text=/.test(selector), `"${selector}" is not plain CSS`);
        }
    }
});

test('the selectors avoid generated class names except for the speaking indicators', () => {
    // Meet's class names change between releases. Only the speaking and level
    // indicators have no accessible equivalent, and they are logged so a live
    // run can check them.
    for (const [key, value] of Object.entries({ ...MEET_SELECTORS, ...MEET_IN_PAGE_SELECTORS })) {
        if (key === 'speakingIndicator' || key === 'levelIndicator' || key === 'tileName') continue;
        for (const selector of Array.isArray(value) ? value : [value]) {
            assert.ok(!/(^|[\s>+~])\.[A-Za-z]/.test(selector), `${key}: "${selector}" depends on a class name`);
        }
    }
});

test('the Leave call check cannot match the pre-join screen', () => {
    // The admission wait treats any of these as "in the meeting".
    for (const selector of MEET_IN_PAGE_SELECTORS.leaveCall) {
        assert.match(selector, /Leave call/);
    }
});

test('the time a message group header shows is read when there is exactly one', () => {
    assert.equal(timeFromMeetGroupHeader('Alice Smith 10:32 AM'), '10:32 AM');
    assert.equal(timeFromMeetGroupHeader('Alice Smith 14:05'), '14:05');
    assert.equal(timeFromMeetGroupHeader('Alice Smith'), null);
    assert.equal(timeFromMeetGroupHeader('Alice 10:32 AM Bob 10:33 AM'), null);
    assert.equal(timeFromMeetGroupHeader(null), null);
});

// ------------------------------------------------- the level indicator and the fallback

// The class list a live meeting showed on a silent participant's level indicator.
const SILENT_LEVEL = 'IisKdb GF8M7d  gjg47c YFyDbd iPFm3e VeFZv';

test('the level indicator reads as speaking when it is shown without the silent class', () => {
    assert.equal(MEET_IN_PAGE_SELECTORS.levelIndicator, '.IisKdb');
    assert.equal(MEET_IN_PAGE_SELECTORS.silentIndicatorClass, 'gjg47c');
    assert.equal(meetIndicatorSpeaking(SILENT_LEVEL, true), false, 'the silent class list');
    assert.equal(meetIndicatorSpeaking('IisKdb GF8M7d YFyDbd iPFm3e VeFZv', true), true);
    assert.equal(meetIndicatorSpeaking('IisKdb GF8M7d YFyDbd', false), false, 'not rendered');
    assert.equal(meetIndicatorSpeaking(null, true), false, "no indicator (the VP's own tile)");
    // A class that merely contains the silent one is not it.
    assert.equal(meetIndicatorSpeaking('IisKdb xgjg47cx', true), true);
});

test('a tile is speaking by its level indicator, the observer, or a speaking class', () => {
    const silent = { indicatorClasses: SILENT_LEVEL, indicatorVisible: true, heardRecently: false, speakingClassVisible: false };
    assert.equal(meetTileSpeaking(silent), false);
    assert.equal(meetTileSpeaking({ ...silent, indicatorClasses: 'IisKdb GF8M7d' }), true);
    assert.equal(meetTileSpeaking({ ...silent, heardRecently: true }), true);
    assert.equal(meetTileSpeaking({ ...silent, speakingClassVisible: true }), true);
    assert.equal(meetTileSpeaking({ ...silent, indicatorClasses: null }), false);
});

test('the one named participant other than the VP is found, and only when there is exactly one', () => {
    const ids = ['LMA (Bob)', 'LMA'];
    assert.equal(
        meetSoleOtherParticipant([{ name: 'LMA (Bob)', speaking: false }, { name: 'Alice', speaking: false }], ids),
        'Alice',
    );
    assert.equal(
        meetSoleOtherParticipant([{ name: 'Alice', speaking: false }, { name: 'Alice (Presentation)', speaking: false }], ids),
        'Alice',
        'two tiles of one participant',
    );
    assert.equal(meetSoleOtherParticipant([{ name: 'Alice', speaking: false }, { name: 'Carol', speaking: false }], ids), null);
    assert.equal(meetSoleOtherParticipant([{ name: 'LMA (Bob)', speaking: false }, { name: null, speaking: false }], ids), null);
    assert.equal(meetSoleOtherParticipant([], ids), null);
});

test('with no tile speaking, the one other participant is reported as the speaker', () => {
    const ids = ['LMA (Bob)', 'LMA'];
    const two = [
        { name: 'LMA (Bob)', speaking: false },
        { name: 'Alice', speaking: false },
    ];
    assert.deepEqual(chooseMeetSpeaker(two, ids, null), { speaker: 'Alice', source: 'sole-participant' });
    // The VP's own tile reading as speaking changes nothing.
    assert.deepEqual(chooseMeetSpeaker([{ ...two[0], speaking: true }, two[1]], ids, null), {
        speaker: 'Alice',
        source: 'sole-participant',
    });
});

test('a speaking tile wins over the fallback, and with two others and none speaking nobody is reported', () => {
    const ids = ['LMA'];
    assert.deepEqual(chooseMeetSpeaker([{ name: 'Alice', speaking: true }], ids, null), { speaker: 'Alice', source: 'tile' });
    const three = [
        { name: 'LMA', speaking: false },
        { name: 'Alice', speaking: false },
        { name: 'Carol', speaking: false },
    ];
    assert.equal(chooseMeetSpeaker(three, ids, 'Alice'), null, 'the current speaker is left as it is');
    assert.deepEqual(chooseMeetSpeaker([three[0], three[1], { ...three[2], speaking: true }], ids, 'Alice'), {
        speaker: 'Carol',
        source: 'tile',
    });
});

// ---------------------------------------------------------------- the guest choice

test('the guest choice is recognised by the wording seen live, with or without its arrow icon', () => {
    assert.equal(isMeetGuestChoiceLabel('Continue as guest'), true);
    assert.equal(isMeetGuestChoiceLabel('Continue as guest\narrow_forward'), true);
    assert.equal(isMeetGuestChoiceLabel('  CONTINUE   AS GUEST '), true);
    assert.equal(isMeetGuestChoiceLabel('Join as a guest'), true);
    assert.equal(isMeetGuestChoiceLabel('Continue without signing in'), true);
    assert.equal(isMeetGuestChoiceLabel('Use without an account'), true);
});

test('the sign-in controls and the join buttons are not the guest choice', () => {
    for (const text of [
        'Sign in with Google',
        'Or sign in to join',
        'Sign in',
        'Ask to join',
        'Join now',
        "Guests can't continue as guest in this meeting",
        'By signing in, you allow Google Meet to show your name and email address',
        '',
        null,
    ]) {
        assert.equal(isMeetGuestChoiceLabel(text), false, String(text));
    }
});

/** A stand-in for a page element, enough for findMeetGuestChoiceInPage. */
function fakeElement(text: string, opts: { label?: string; visible?: boolean } = {}) {
    const attrs: Record<string, string> = {};
    if (opts.label) attrs['aria-label'] = opts.label;
    const size = opts.visible === false ? 0 : 40;
    return {
        innerText: text,
        textContent: text,
        attrs,
        getBoundingClientRect: () => ({ width: size, height: size }),
        getAttribute: (name: string) => attrs[name] ?? null,
        setAttribute: (name: string, value: string) => {
            attrs[name] = value;
        },
    };
}

function withDocument<T>(elements: ReturnType<typeof fakeElement>[], fn: () => T): T {
    const g = globalThis as unknown as { document?: unknown };
    const before = g.document;
    g.document = { querySelectorAll: () => elements };
    try {
        return fn();
    } finally {
        g.document = before;
    }
}

test('on the screen seen live, the guest choice is found and marked, not the sign-in button', () => {
    const signIn = fakeElement('Sign in with Google');
    const guest = fakeElement('Continue as guest\narrow_forward');
    const found = withDocument([signIn, guest], () =>
        findMeetGuestChoiceInPage({ pattern: MEET_GUEST_CHOICE_TEXT, mark: MEET_GUEST_CHOICE_MARK }),
    );
    assert.equal(found, 'continue as guest arrow_forward');
    assert.equal(guest.attrs[MEET_GUEST_CHOICE_MARK], '1');
    assert.equal(signIn.attrs[MEET_GUEST_CHOICE_MARK], undefined);
});

test('a guest choice named only by its aria-label is found', () => {
    const iconOnly = fakeElement('arrow_forward', { label: 'Continue as guest' });
    const found = withDocument([iconOnly], () => findMeetGuestChoiceInPage({ pattern: MEET_GUEST_CHOICE_TEXT, mark: null }));
    assert.equal(found, 'continue as guest');
    assert.equal(iconOnly.attrs[MEET_GUEST_CHOICE_MARK], undefined);
});

test('a sign-in-only screen, or a hidden guest choice, gives no guest choice', () => {
    const signInOnly = [fakeElement('Sign in'), fakeElement('Sign in with Google')];
    assert.equal(withDocument(signInOnly, () => findMeetGuestChoiceInPage({ pattern: MEET_GUEST_CHOICE_TEXT, mark: null })), null);
    const hidden = [fakeElement('Continue as guest', { visible: false })];
    assert.equal(withDocument(hidden, () => findMeetGuestChoiceInPage({ pattern: MEET_GUEST_CHOICE_TEXT, mark: null })), null);
});

test('a shared screen is not counted as a person present', () => {
    // As a Meet page shows it now: the presentation's own tile, named by its controls.
    const presentation = ["Unpin Bob Strahan's presentation from your main screen", "You can't remotely mute Bob Strahan's presentation", 'More options for Bob Strahan'];
    const camera = (name: string) => [`Pin ${name} to your main screen`, `You can't remotely mute ${name}'s microphone`, `More options for ${name}`];
    const people = [camera('Ana Silva'), camera('Bo Chen'), camera('Bob Strahan'), camera('LMA')];
    // A share starting: Meet's count goes up by one, the people present do not.
    assert.equal(meetPeopleCountWithoutPresentations(4, people), 4);
    assert.equal(meetPeopleCountWithoutPresentations(5, [...people, presentation]), 4);
    // A share stopping: the count and the tile go together, so the people present stay 4.
    assert.equal(meetPeopleCountWithoutPresentations(4, people), 4);
    // Older pages named the tile itself.
    assert.equal(meetPeopleCountWithoutPresentations(3, [['Ana'], ['Bo (Presentation)'], ['Cy']]), 2);
    assert.equal(meetPeopleCountWithoutPresentations(1, [presentation]), 1, 'never below the VP itself');
});

test('a camera tile whose participant name contains "presentation" is counted as a person present', () => {
    const camera = (name: string) => [`Pin ${name} to your main screen`, `You can't remotely mute ${name}'s microphone`, `More options for ${name}`];
    assert.equal(meetPeopleCountWithoutPresentations(3, [camera('Presentation Team'), camera("Sam's presentation laptop"), camera('LMA')]), 3);
    assert.equal(meetPeopleCountWithoutPresentations(2, [camera('Sam\u2019s presentation laptop'), camera('LMA')]), 2);
});

test('one presentation showing on two tiles is taken off the count once', () => {
    const stage = ["Unpin Bob Strahan's presentation from your main screen", "You can't remotely mute Bob Strahan's presentation"];
    const filmstrip = ['Pin Bob Strahan\u2019s presentation to your main screen', "More options for Bob Strahan's presentation"];
    assert.equal(meetPeopleCountWithoutPresentations(4, [['Pin Ana to your main screen'], ['Pin LMA to your main screen'], stage, filmstrip]), 3);
    // An unnamed presentation tile alongside a named one is the same presentation.
    assert.equal(meetPeopleCountWithoutPresentations(4, [stage, ["You can't remotely mute this presentation"]]), 3);
    assert.equal(meetPeopleCountWithoutPresentations(3, [['You can\u2019t remotely mute this presentation']]), 2);
});

test('two presenters are each taken off the count', () => {
    const presentation = (name: string) => [`Pin ${name}'s presentation to your main screen`, `You can't remotely mute ${name}'s presentation`];
    assert.equal(meetPeopleCountWithoutPresentations(5, [['Pin Ana to your main screen'], presentation('Ana'), presentation('Bo Chen')]), 3);
});

test("a presentation's own controls show the key-frame sampler that a screen is shared", () => {
    assert.equal(meetPresentationShown(["Unpin Bob Strahan's presentation from your main screen"]), true);
    assert.equal(meetPresentationShown(["You can't remotely mute this presentation"]), true);
    assert.equal(meetPresentationShown(['Pin Bo Chen to your main screen', "You can't remotely mute Bo Chen's microphone"]), false);
});
