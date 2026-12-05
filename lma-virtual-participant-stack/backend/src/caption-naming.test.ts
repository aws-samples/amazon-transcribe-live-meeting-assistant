/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Naming voice labels from the platform's captions (caption-naming.ts): the
 * text comparison, the evidence thresholds, the re-check on every match, the
 * precedence of a name somebody set on the meeting page, and the fallback to
 * the existing naming when there is no caption evidence. Pure: the caption log
 * is fed directly, as caption-runtime.ts feeds it from the page.
 */
import { strict as assert } from 'node:assert';
import { describe, it } from 'node:test';
import {
    CAPTION_SPEAKER_NAMES_DEFAULT,
    CaptionLog,
    CaptionNaming,
    DEFAULT_CAPTION_THRESHOLDS,
    RowAttribution,
    alignCaptionName,
    captionSpeakerNamesSetting,
    captionWords,
    isSettledSpeaker,
    noteSpeakerIdentities,
    settledStoredSpeakers,
    textMatchScore,
} from './caption-naming.js';

/** What speaker-fusion.ts named a row, before the captions. */
const page = (name: string, label = 'spk_0'): RowAttribution => ({ speaker: `${name} (${label})`, name, source: 'page' });

const SENTENCES = [
    'we should ship the release on thursday after the review',
    'the dashboard numbers look better than last quarter',
    'can somebody send me the notes from the design meeting',
    'i think the migration plan needs one more week of testing',
    'let us move the customer call to friday afternoon',
    'the budget for the next phase has not been approved yet',
    'please add the security review to the launch checklist',
    'our latency went down after the cache change landed',
];

/** A caption log and a naming instance over it, with a clock the test moves. */
const setup = (settled: (s: string) => boolean = () => false) => {
    const log = new CaptionLog();
    const naming = new CaptionNaming(log, settled);
    let line = 0;
    return {
        log,
        naming,
        /** A caption line shown over [at, at + 3]. */
        caption: (speaker: string, text: string, at: number) => {
            const key = `t:${(line += 1)}`;
            log.note(key, speaker, text, at);
            log.note(key, speaker, text, at + 3);
        },
        /** A final row of `label`, named `fused` by speaker-fusion.ts. */
        row: (label: string, text: string, at: number, fused = page('Page Name', label), rowId?: string) =>
            naming.nameFinal({ label, text, startSec: at, endSec: at + 3, rowId }, fused),
    };
};

describe('comparing a caption line with a row', () => {
    it('folds case, accents and punctuation', () => {
        assert.deepEqual(captionWords("Okay, José — it's DONE."), ['okay', 'jose', 'its', 'done']);
    });

    it('scores the shorter text by how much of it the longer one contains', () => {
        const row = captionWords('the dashboard numbers look better');
        const block = captionWords('so anyway the dashboard numbers look better than last quarter honestly');
        assert.equal(textMatchScore(row, block), 1);
        assert.equal(textMatchScore(block, row), 1);
    });

    it('does not match texts that share only common words', () => {
        const a = captionWords('i think that is the right plan for the team');
        const b = captionWords('the plan i think is right for that team');
        assert.ok(textMatchScore(a, b) < DEFAULT_CAPTION_THRESHOLDS.matchScore);
    });

    it('does not compare texts shorter than the minimum', () => {
        assert.equal(textMatchScore(captionWords('yes okay sure'), captionWords('yes okay sure')), 0);
    });

    it('tolerates a few words the two recognisers heard differently', () => {
        const row = captionWords('we should ship the release on thursday after the review');
        const caption = captionWords('we should ship the release on Thursday after a review');
        assert.ok(textMatchScore(row, caption) >= DEFAULT_CAPTION_THRESHOLDS.matchScore);
    });
});

describe('naming a label', () => {
    it('needs two matched lines: one is not enough', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 10);
        const first = t.row('spk_0', SENTENCES[0], 10);
        assert.equal(first.source, 'page');
        assert.equal(first.speaker, 'Page Name (spk_0)');
        t.caption('Ana Ruiz', SENTENCES[1], 20);
        const second = t.row('spk_0', SENTENCES[1], 20);
        assert.deepEqual(second, { speaker: 'Ana Ruiz (spk_0)', name: 'Ana Ruiz', source: 'caption' });
    });

    it('names the label after the person 75% or more of its matched lines name', () => {
        const t = setup();
        ['Ana Ruiz', 'Ana Ruiz', 'Ana Ruiz', 'Sam Lee'].forEach((who, i) => t.caption(who, SENTENCES[i], i * 10));
        for (let i = 0; i < 3; i += 1) t.row('spk_0', SENTENCES[i], i * 10);
        const fourth = t.row('spk_0', SENTENCES[3], 30);
        assert.equal(fourth.name, 'Ana Ruiz', '3 of 4 is 75%');
        assert.deepEqual(t.naming.evidenceFor('spk_0'), { matches: 4, leader: 'Ana Ruiz', agreeing: 3, named: 'Ana Ruiz' });
    });

    it('does not name a label whose lines are split below 75%', () => {
        const t = setup();
        ['Ana Ruiz', 'Sam Lee', 'Ana Ruiz'].forEach((who, i) => t.caption(who, SENTENCES[i], i * 10));
        let last: RowAttribution | undefined;
        for (let i = 0; i < 3; i += 1) last = t.row('spk_0', SENTENCES[i], i * 10);
        assert.equal(last?.source, 'page', '2 of 3 is below 75%');
        assert.equal(t.naming.nameOf('spk_0'), undefined);
    });

    it('re-checks on every new line, so a label that carries a second voice loses its caption name', () => {
        // The engine giving two people one label: the second person's lines
        // bring the share down, and the label's later rows go back to the
        // existing naming rather than all being given the first person's name.
        const t = setup();
        ['Ana Ruiz', 'Ana Ruiz', 'Sam Lee'].forEach((who, i) => t.caption(who, SENTENCES[i], i * 10));
        t.row('spk_0', SENTENCES[0], 0);
        assert.equal(t.row('spk_0', SENTENCES[1], 10).source, 'caption');
        const third = t.row('spk_0', SENTENCES[2], 20, page('Sam Lee'));
        assert.deepEqual(third, page('Sam Lee'), '2 of 3 no longer holds');
        t.caption('Ana Ruiz', SENTENCES[3], 30);
        t.caption('Ana Ruiz', SENTENCES[4], 40);
        t.row('spk_0', SENTENCES[3], 30);
        const fifth = t.row('spk_0', SENTENCES[4], 40);
        assert.equal(fifth.name, 'Ana Ruiz', '4 of 5 is 80% again');
    });

    it('keeps each label to its own evidence', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        t.caption('Sam Lee', SENTENCES[2], 20);
        t.caption('Sam Lee', SENTENCES[3], 30);
        t.row('spk_0', SENTENCES[0], 0);
        t.row('spk_0', SENTENCES[1], 10);
        t.row('spk_1', SENTENCES[2], 20, page('Page Name', 'spk_1'));
        t.row('spk_1', SENTENCES[3], 30, page('Page Name', 'spk_1'));
        assert.equal(t.naming.nameOf('spk_0'), 'Ana Ruiz');
        assert.equal(t.naming.nameOf('spk_1'), 'Sam Lee');
    });

    it('matches a row with a caption line that arrives after it', () => {
        // Captions usually lead the transcript, but a row that found no line is
        // tried again with every later row.
        const t = setup();
        t.row('spk_0', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[0], 1);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        assert.equal(t.row('spk_0', SENTENCES[1], 10).name, 'Ana Ruiz');
    });

    it('ignores caption lines outside the time window', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        // The same words, said again a minute later by somebody else.
        t.row('spk_0', SENTENCES[0], 60);
        assert.equal(t.row('spk_0', SENTENCES[1], 70).source, 'page');
        assert.equal(t.naming.evidenceFor('spk_0').matches, 0);
    });

    it('counts a re-sent final once, and gives it the name it was first given', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        const first = t.row('spk_0', SENTENCES[0], 0, page('Page Name'), 'row-1');
        const again = t.row('spk_0', SENTENCES[0], 0, page('Page Name'), 'row-1');
        assert.deepEqual(again, first);
        assert.equal(t.naming.evidenceFor('spk_0').matches, 1);
    });

    it('names a partial from the evidence so far, adding none', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        t.row('spk_0', SENTENCES[0], 0);
        t.row('spk_0', SENTENCES[1], 10);
        assert.equal(t.naming.namePartial('spk_0', page('Bob Strahan')).name, 'Ana Ruiz');
        assert.deepEqual(t.naming.namePartial('spk_1', page('Bob Strahan', 'spk_1')), page('Bob Strahan', 'spk_1'));
        assert.equal(t.naming.evidenceFor('spk_0').matches, 2);
    });

    it('reads a bare Amazon Transcribe voice index as its voice id', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        t.row('0', SENTENCES[0], 0);
        assert.equal(t.row('0', SENTENCES[1], 10).speaker, 'Ana Ruiz (spk_0)');
    });
});

describe('falling back to the existing naming', () => {
    it('changes nothing when there are no captions', () => {
        const t = setup();
        for (let i = 0; i < 6; i += 1) {
            const fused = page('Ana Ruiz');
            assert.equal(t.row('spk_0', SENTENCES[i], i * 10, fused), fused);
        }
    });

    it('leaves a row with no voice label, or an enrolled name, as speaker-fusion named it', () => {
        const t = setup();
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        const bare: RowAttribution = { speaker: 'Bob', name: 'Bob', source: 'page' };
        const enrolled: RowAttribution = { speaker: 'Priya Shah', name: 'Priya Shah', source: 'enrolled' };
        assert.equal(t.naming.nameFinal({ label: undefined, text: SENTENCES[0], startSec: 0, endSec: 3 }, bare), bare);
        assert.equal(t.naming.nameFinal({ label: 'Priya Shah', text: SENTENCES[0], startSec: 0, endSec: 3 }, enrolled), enrolled);
    });
});

describe('a name somebody set on the meeting page', () => {
    it('is not overridden: the label keeps the speaker the person named', () => {
        const t = setup((stored) => stored === 'Bob Strahan (spk_0)');
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        t.row('spk_0', SENTENCES[0], 0, page('Bob Strahan'));
        const second = t.row('spk_0', SENTENCES[1], 10, page('Bob Strahan'));
        assert.deepEqual(second, page('Bob Strahan'));
        assert.equal(t.naming.nameOf('spk_0'), 'Ana Ruiz', 'the evidence is still counted');
    });

    it('keeps a speaker the captions wrote, once somebody has named it, even when the evidence changes', () => {
        let named = false;
        const t = setup((stored) => named && stored === 'Ana Ruiz (spk_0)');
        t.caption('Ana Ruiz', SENTENCES[0], 0);
        t.caption('Ana Ruiz', SENTENCES[1], 10);
        t.row('spk_0', SENTENCES[0], 0);
        assert.equal(t.row('spk_0', SENTENCES[1], 10).speaker, 'Ana Ruiz (spk_0)');
        named = true; // Somebody renames "Ana Ruiz (spk_0)" on the Speakers panel.
        ['Sam Lee', 'Sam Lee', 'Sam Lee'].forEach((who, i) => t.caption(who, SENTENCES[2 + i], 20 + i * 10));
        let later: RowAttribution | undefined;
        for (let i = 0; i < 3; i += 1) later = t.row('spk_0', SENTENCES[2 + i], 20 + i * 10, page('Sam Lee'));
        assert.equal(later?.speaker, 'Ana Ruiz (spk_0)');
    });

    it('is read from the meeting record: named, locked or merged voices on the remote channel', () => {
        const raw = JSON.stringify({
            version: 1,
            identities: {
                'REMOTE#Bob Strahan (spk_0)': { name: 'Bob', status: 'confirmed', source: 'manual' },
                'REMOTE#Ana Ruiz (spk_1)': { name: 'Ana', status: 'proposed' },
                'REMOTE#Sam Lee (spk_2)': { name: '', locked: true },
                'CALLER#Old Spelling (spk_3)': { name: 'Old', status: 'confirmed' },
                'LOCAL#LMA (spk_0)': { name: 'Assistant', status: 'confirmed' },
            },
            merges: { 'REMOTE#Priya (spk_4)': 'REMOTE#Bob Strahan (spk_0)' },
        });
        assert.deepEqual(
            [...settledStoredSpeakers(raw)].sort(),
            ['Bob Strahan (spk_0)', 'Old Spelling (spk_3)', 'Priya (spk_4)', 'Sam Lee (spk_2)'],
        );
        noteSpeakerIdentities(raw);
        assert.equal(isSettledSpeaker('Bob Strahan (spk_0)'), true);
        assert.equal(isSettledSpeaker('Ana Ruiz (spk_1)'), false, 'a suggestion nobody confirmed settles nothing');
        noteSpeakerIdentities('not json');
        assert.equal(isSettledSpeaker('Bob Strahan (spk_0)'), false);
    });
});

describe('the caption log', () => {
    it('updates a growing line in place and forgets lines older than it keeps', () => {
        const log = new CaptionLog(30);
        log.note('a', 'Ana', 'one two', 0);
        log.note('a', 'Ana', 'one two three four', 2);
        assert.equal(log.size, 1);
        assert.deepEqual(log.near(0, 1, 0)[0]?.words, ['one', 'two', 'three', 'four']);
        log.note('b', 'Sam', 'five six seven eight', 40);
        assert.equal(log.size, 1);
        log.clear();
        assert.equal(log.size, 0);
    });

    it('drops a line once it is older than it keeps, with no later caption', () => {
        const log = new CaptionLog(90);
        log.note('a', 'Ana', SENTENCES[0], 0);
        log.prune(60);
        assert.equal(log.size, 1);
        log.prune(91);
        assert.equal(log.size, 0);
        log.note('b', 'Sam', SENTENCES[1], 0);
        assert.deepEqual(log.near(200, 203, 20), [], 'a lookup well after it drops it too');
        assert.equal(log.size, 0);
    });

    it('takes no line without a speaker', () => {
        const log = new CaptionLog();
        log.note('a', '  ', SENTENCES[0], 0);
        assert.equal(log.size, 0);
    });
});

describe('spelling a caption name as the roster does', () => {
    it('prefers the roster spelling, ignoring case, accents and a guest marker', () => {
        const roster = ['Ana Ruiz', 'José Ortega (Guest)', 'Sam Lee'];
        assert.equal(alignCaptionName('Ana Ruiz', roster), 'Ana Ruiz');
        assert.equal(alignCaptionName('Jose Ortega', roster), 'José Ortega (Guest)');
        assert.equal(alignCaptionName('sam lee (External)', roster), 'Sam Lee');
        assert.equal(alignCaptionName('Priya  Shah', roster), 'Priya Shah', 'a name the roster has not shown is kept');
    });
});

describe('the setting', () => {
    it('is on unless the configuration turns it off', () => {
        assert.equal(CAPTION_SPEAKER_NAMES_DEFAULT, true);
        assert.equal(captionSpeakerNamesSetting({}), true);
        assert.equal(captionSpeakerNamesSetting({ CAPTION_SPEAKER_NAMES: 'false' }), false);
        assert.equal(captionSpeakerNamesSetting({ CAPTION_SPEAKER_NAMES: 'TRUE' }), true);
        assert.equal(captionSpeakerNamesSetting({ CAPTION_SPEAKER_NAMES: 'nonsense' }), true);
    });
});
