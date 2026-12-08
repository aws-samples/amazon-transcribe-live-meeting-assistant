import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import {
    AcsActiveSpeakerTracker,
    type AcsParticipantView,
    type DominantSpeakers,
    matchParticipantId,
} from './acs-active-speaker.js';

const SAM = '8:orgid:sam';
const DANA = '8:orgid:dana';

/** The two remote participants, with who the call state flags as speaking. */
const roster = (speaking: string[] = []): AcsParticipantView[] => [
    { id: DANA, displayName: 'Dana Groß', isSpeaking: speaking.includes(DANA) },
    { id: SAM, displayName: 'Lee, Sam', isSpeaking: speaking.includes(SAM) },
];

const source = (name: string): string =>
    readFileSync(new URL(`./${name}`, import.meta.url).pathname.replace('/dist/', '/src/'), 'utf8');

test('names nobody before anybody has spoken', () => {
    const t = new AcsActiveSpeakerTracker();
    assert.equal(t.pick(roster(), null, 0), null);
});

test('names the only participant speaking', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    assert.deepEqual(t.pick(roster([SAM]), null, 100), { id: SAM, name: 'Lee, Sam', basis: 'only-speaker' });
});

test('keeps the speaker who is still talking when a listener makes a short sound', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    assert.equal(t.pick(roster([SAM]), null, 500)?.name, 'Lee, Sam');
    // A cough from Dana while Sam carries on talking.
    t.noteSpeaking(DANA, true, 900);
    const during = t.pick(roster([SAM, DANA]), null, 1000);
    assert.equal(during?.name, 'Lee, Sam');
    assert.equal(during?.basis, 'still-speaking');
    t.noteSpeaking(DANA, false, 1200);
    assert.equal(t.pick(roster([SAM]), null, 1500)?.name, 'Lee, Sam');
});

test('a listener\'s short sound during a whole turn never takes the name (replay of a 1:1 meeting)', () => {
    // Sam talks for 60 s; Dana makes a short sound every 4 s. Picked every
    // 500 ms, as teams-sdk.ts does. Every pick must name Sam.
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    for (let now = 0; now <= 60_000; now += 100) {
        const blip = now % 4000 >= 1000 && now % 4000 < 1300;
        if (now % 4000 === 1000) t.noteSpeaking(DANA, true, now);
        if (now % 4000 === 1300) t.noteSpeaking(DANA, false, now);
        if (now % 500 === 0) {
            const pick = t.pick(roster(blip ? [SAM, DANA] : [SAM]), null, now);
            assert.equal(pick?.name, 'Lee, Sam', `at ${now} ms`);
        }
    }
});

test('the name passes when the speaker stops and the other person goes on', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    t.pick(roster([SAM]), null, 100);
    t.noteSpeaking(DANA, true, 200);
    assert.equal(t.pick(roster([SAM, DANA]), null, 300)?.name, 'Lee, Sam');
    t.noteSpeaking(SAM, false, 400);
    assert.equal(t.pick(roster([DANA]), null, 500)?.name, 'Dana Groß');
});

test('with several speaking and none named among them, the longest speaking is named', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(DANA, true, 0);
    t.noteSpeaking(SAM, true, 300);
    const pick = t.pick(roster([SAM, DANA]), null, 500);
    assert.equal(pick?.name, 'Dana Groß');
    assert.equal(pick?.basis, 'longest-speaking');
});

test('the last speaker keeps the name through a pause', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    t.pick(roster([SAM]), null, 100);
    t.noteSpeaking(SAM, false, 200);
    const pick = t.pick(roster(), null, 500);
    assert.equal(pick?.name, 'Lee, Sam');
    assert.equal(pick?.basis, 'last-heard');
});

test('a whole turn between two picks is still named', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    t.pick(roster([SAM]), null, 100);
    t.noteSpeaking(SAM, false, 150);
    // Dana says "yes" entirely between two picks.
    t.noteSpeaking(DANA, true, 200);
    t.noteSpeaking(DANA, false, 450);
    const pick = t.pick(roster(), null, 500);
    assert.equal(pick?.name, 'Dana Groß');
    assert.equal(pick?.basis, 'short-turn');
    // Not named again on the next pick as a short turn: it is the last speaker now.
    assert.equal(t.pick(roster(), null, 1000)?.basis, 'last-heard');
});

test('a speaking flag in the call state counts without an event', () => {
    const t = new AcsActiveSpeakerTracker();
    assert.equal(t.pick(roster([DANA]), null, 0)?.name, 'Dana Groß');
    // And clears when the state and events both say nobody is speaking...
    t.noteSpeaking(DANA, false, 100);
    t.noteSpeaking(SAM, true, 200);
    assert.equal(t.pick(roster([SAM]), null, 300)?.name, 'Lee, Sam');
});

test('the dominant speaker is named when the list has just changed', () => {
    const t = new AcsActiveSpeakerTracker();
    // Dana's flag is stuck on (background noise), Sam's never set.
    const dominant: DominantSpeakers = { ids: [SAM, DANA], timestamp: 1000 };
    const pick = t.pick(roster([DANA]), dominant, 1100);
    assert.equal(pick?.name, 'Lee, Sam');
    assert.equal(pick?.basis, 'dominant');
});

test('an unchanged dominant speaker stays named while nobody or they are speaking', () => {
    const t = new AcsActiveSpeakerTracker();
    const dominant: DominantSpeakers = { ids: [SAM], timestamp: 1000 };
    t.pick(roster(), dominant, 1100);
    assert.equal(t.pick(roster(), dominant, 1600)?.basis, 'dominant');
    assert.equal(t.pick(roster([SAM]), dominant, 2100)?.name, 'Lee, Sam');
    // An unchanged list naming somebody who stopped yields to who is speaking.
    t.noteSpeaking(DANA, true, 2200);
    const pick = t.pick(roster([DANA]), dominant, 2600);
    assert.equal(pick?.name, 'Dana Groß');
    assert.equal(pick?.basis, 'only-speaker');
});

test('a dominant entry that is not a remote participant (the VP itself) is skipped', () => {
    const t = new AcsActiveSpeakerTracker();
    const dominant: DominantSpeakers = { ids: ['8:acs:the-vp', DANA], timestamp: 1 };
    assert.equal(t.pick(roster(), dominant, 10)?.name, 'Dana Groß');
});

test('a participant who left is not named, and one with no display name is ignored', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking(SAM, true, 0);
    t.noteSpeaking('8:orgid:nameless', true, 0);
    const onlyDana: AcsParticipantView[] = [
        { id: DANA, displayName: 'Dana Groß', isSpeaking: false },
        { id: '8:orgid:nameless', displayName: '', isSpeaking: true },
    ];
    assert.equal(t.pick(onlyDana, null, 100), null);
});

test('an event with no id is ignored', () => {
    const t = new AcsActiveSpeakerTracker();
    t.noteSpeaking('', true, 0);
    assert.equal(t.pick(roster(), null, 100), null);
});

test('matchParticipantId matches by flattened id, then by raw id, else nothing', () => {
    const participants = [
        { id: DANA, rawId: '8:orgid:dana' },
        { id: 'flat-sam', rawId: '8:orgid:sam-raw' },
    ];
    assert.equal(matchParticipantId(DANA, undefined, participants), DANA);
    assert.equal(matchParticipantId('other-flattening', '8:orgid:sam-raw', participants), 'flat-sam');
    assert.equal(matchParticipantId('unknown', 'unknown-raw', participants), '');
    assert.equal(matchParticipantId('', undefined, participants), '');
});

test('the ACS page records speech ends and does not guess a speaker from an unmatched event', () => {
    const page = source('teams-sdk-page.ts');
    const handler = page.slice(page.indexOf("adapter.on('isSpeakingChanged'"), page.indexOf("adapter.on('chatInitialized'"));
    assert.doesNotMatch(handler, /if \(!e \|\| !e\.isSpeaking\) return;/);
    assert.match(handler, /speakerTracker\.noteSpeaking\(id, !!e\.isSpeaking, Date\.now\(\)\)/);
    // No fallback that names whoever the state flags as speaking.
    assert.doesNotMatch(page, /p\.isSpeaking && p\.displayName\) return p\.displayName/);
    assert.match(page, /call\.dominantSpeakers/);
});

test('the ACS join reads the speaker on its own short timer and stops it at the end', () => {
    const sdk = source('teams-sdk.ts');
    assert.match(sdk, /const SPEAKER_POLL_MS = 500;/);
    assert.match(sdk, /__lmaPickSpeaker\?\.\(\)/);
    assert.match(sdk, /clearInterval\(monitorTimer\);\s*clearInterval\(speakerTimer\);/);
    // The 3 s monitor no longer reads the speaker.
    const monitor = sdk.slice(sdk.indexOf('const monitorTimer'), sdk.indexOf('clearInterval(monitorTimer)'));
    assert.doesNotMatch(monitor, /__lmaActiveSpeaker/);
    // Page lines marked as debug are logged at DEBUG.
    assert.match(sdk, /\[LMA-TeamsSDK\]\[debug\]'\)\) \{\s*log\.debug/);
});
