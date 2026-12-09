/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A spoken consent reply is attributed to the participant its transcript row
 * is named after (docs/meeting-consent.md, Spoken replies, "Who said it"), on both
 * engines: driven through the transcription service's own handlers and the
 * real Kinesis writer (only `sendRecord` is stubbed), reading what reaches the
 * consent flow (spoken-replies.ts).
 *
 * The Amazon Transcribe replay has the shape of a two-person Zoom meeting
 * (web client, voice separation on): one person said a short objection three
 * times under the other person's long-proven voice label while the page
 * showed the speaker. Names are placeholders; times are the measured ones,
 * moved to start the meeting at 0.
 */
import { strict as assert } from 'node:assert';
import { afterEach, beforeEach, describe, it } from 'node:test';

process.env.LOCAL_TEST = 'true';
delete process.env.CALL_DATA_STREAM_NAME;

// eslint-disable-next-line import/first
import type { AsrSegment } from './asr-microvm-client.js';
// eslint-disable-next-line import/first
import { kinesisStreamManager } from './kinesis-stream.js';
// eslint-disable-next-line import/first
import { speakerLinkFor } from './meeting-consent.js';
// eslint-disable-next-line import/first
import { normalizeParticipantName } from './consent-matcher.js';
// eslint-disable-next-line import/first
import { RosterTimeline } from './roster-timeline.js';
// eslint-disable-next-line import/first
import { rosterLagSeconds, transcriptionService } from './scribe.js';
// eslint-disable-next-line import/first
import { onSpokenUtterance, spokenReplyAttribution, spokenReplySpeaker, type SpokenUtterance } from './spoken-replies.js';

type Row = { EventType: string; SegmentId?: string; Speaker?: string; Transcript?: string; IsPartial?: boolean };

const service = transcriptionService as unknown as {
    isTranscribing: boolean;
    transcribeTimeOffsetSeconds: number;
    sessionAudioBytes: number;
    sessionClockBase: number;
    rosterTimeline: RosterTimeline;
    rosterNameFor: (start: number, end: number) => string | undefined;
    rosterCoverageFor: (start: number, end: number) => Map<string, number>;
    handleTranscriptEvents: (response: unknown, stereo?: boolean) => Promise<void>;
    handleMeetingAsrSegment: (segment: AsrSegment) => void;
    noteOwnIdentityShown: () => void;
    speakerFusionSession: string | undefined;
};

const writer = kinesisStreamManager as unknown as {
    sendRecord: (record: Row) => Promise<void>;
    setDiarization: (on: boolean) => void;
    setRosterLookup: (lookup: ((start: number, end: number) => string | undefined) | null) => void;
    setRosterCoverage: (coverage: ((start: number, end: number) => Iterable<[string, number]>) | null) => void;
    setRosterSteadySpeaker: (lookup: ((end: number) => { name: string; sinceSec: number } | undefined) | null) => void;
};

const SAM = 'Sam Lee';
const ANA = 'Ana Ruiz';
const sent: Row[] = [];
const heard: SpokenUtterance[] = [];
let stopHearing: () => void = () => {};
const savedLag = process.env.ASR_ROSTER_LAG_SECONDS;

/** One final Amazon Transcribe result, its words spread over [start, end] under one label each run. */
const finalResult = (resultId: string, runs: Array<[string, number, number, string]>) => {
    const items = runs.flatMap(([text, start, end, label]) => {
        const words = text.split(' ');
        const step = (end - start) / words.length;
        return words.map((content, i) => ({
            Content: content,
            Type: 'pronunciation',
            StartTime: start + i * step,
            EndTime: start + (i + 1) * step,
            Speaker: label,
        }));
    });
    return {
        ResultId: resultId,
        IsPartial: false,
        StartTime: runs[0][1],
        EndTime: runs[runs.length - 1][2],
        Alternatives: [{ Transcript: runs.map(([text]) => text).join(' '), Items: items }],
    };
};

/** The rows the results were written as, and what the consent flow heard for each result. */
const transcribe = async (results: unknown[]): Promise<{ rows: Array<[string, string]>; heard: SpokenUtterance[] }> => {
    sent.length = 0;
    heard.length = 0;
    service.isTranscribing = true;
    try {
        await service.handleTranscriptEvents({
            TranscriptResultStream: results.map((result) => ({ TranscriptEvent: { Transcript: { Results: [result] } } })),
        });
    } finally {
        service.isTranscribing = false;
    }
    return {
        rows: sent
            .filter((row) => row.EventType === 'ADD_TRANSCRIPT_SEGMENT')
            .map((row) => [row.Speaker ?? '', row.Transcript ?? '']),
        heard: [...heard],
    };
};

/** The participant the consent flow records a reply for, and whether it links it to its row. */
const recordedFor = (utterance: SpokenUtterance): { name: string | null; linked: boolean } => ({
    name: utterance.speaker,
    linked: !!utterance.speaker && !!speakerLinkFor(utterance.line, normalizeParticipantName(utterance.speaker)),
});

const bare = (speaker: string): string => speaker.replace(/\s*\(spk_\d+\)$/, '');

beforeEach(() => {
    sent.length = 0;
    writer.sendRecord = async (record: Row) => {
        sent.push(record);
    };
    service.rosterTimeline = new RosterTimeline(['LMA (user@example.com)']);
    service.transcribeTimeOffsetSeconds = 0;
    service.sessionAudioBytes = 0;
    service.sessionClockBase = 0;
    service.speakerFusionSession = undefined;
    process.env.ASR_ROSTER_LAG_SECONDS = '0';
    writer.setRosterLookup((start, end) => service.rosterNameFor(start, end));
    writer.setRosterCoverage((start, end) => service.rosterCoverageFor(start, end));
    writer.setRosterSteadySpeaker((end) => service.rosterTimeline.steadySpeaker(end, rosterLagSeconds()));
    writer.setDiarization(true);
    stopHearing = onSpokenUtterance((utterance) => heard.push(utterance));
});

afterEach(() => {
    stopHearing();
    writer.setRosterLookup(null);
    writer.setRosterCoverage(null);
    writer.setRosterSteadySpeaker(null);
    writer.setDiarization(false);
    if (savedLag === undefined) delete process.env.ASR_ROSTER_LAG_SECONDS;
    else process.env.ASR_ROSTER_LAG_SECONDS = savedLag;
});

describe('on Amazon Transcribe, a spoken reply is attributed as its row is named', () => {
    it("names short rows under another person's proven label by the steady page, and the consent flow hears the same name", async () => {
        // One Transcribe session: each session moves the timeline on when it ends.
        service.rosterTimeline.record(0, SAM);
        // The page switches to Ana as she asks, under her own label, and back to Sam at 51.9 s.
        service.rosterTimeline.record(31.0, ANA);
        service.rosterTimeline.record(51.9, SAM);
        const { rows: all, heard: allReplies } = await transcribe([
            // Sam's long turns prove label 0 to him.
            ...[0, 6, 12, 18, 24].map((t, i) => finalResult(`o${i}`, [['so this is how the workflow starts', t, t + 5, '0']])),
            finalResult('q1', [['should I try to object?', 31.0, 31.8, '1']]),
            // Sam's own answer, inside the page's hold: his voice names it.
            finalResult('a1', [['Oh yeah, sure', 32.3, 33.4, '0']]),
            // Ana's three objections under Sam's label.
            finalResult('x1', [['LMA, I object.', 33.5, 35.3, '0']]),
            finalResult('x2', [['LMA, I object.', 40.1, 41.7, '0']]),
            finalResult('x3', [['LMA, I object.', 46.1, 47.8, '0']]),
            // Sam again, the page back on him: his label is still his.
            finalResult('s1', [['all right so I am going to remove it from the meeting', 52.0, 60.0, '0']]),
        ]);
        assert.ok(all.slice(0, 5).every(([speaker]) => speaker === `${SAM} (spk_0)`));
        const rows = all.slice(5);
        const replies = allReplies.slice(5);
        assert.deepEqual(
            rows.map(([speaker]) => speaker),
            [
                `${ANA} (spk_1)`, // label 1 is not proven: the page names it, and it has met only Ana
                `${SAM} (spk_0)`,
                // Too soon after Ana's own label was heard to trust the page.
                `${SAM} (spk_0)`,
                ANA,
                ANA,
                `${SAM} (spk_0)`,
            ],
        );
        // Every reply the consent flow heard names the person its row names,
        // and is linked to that row.
        assert.equal(replies.length, rows.length);
        replies.forEach((reply, i) => {
            assert.deepEqual(recordedFor(reply), { name: bare(rows[i][0]), linked: true }, rows[i][1]);
            assert.equal(reply.line?.speaker, rows[i][0]);
        });
        // The page held Ana steadily over the second and third objections
        // (9.1 s and 15.1 s, nobody else heard): the record takes the page's
        // name, which is also the row's.
        for (const i of [3, 4]) {
            assert.deepEqual(recordedFor(replies[i]), { name: ANA, linked: true });
            assert.equal(rows[i][0], ANA);
        }
        // Not held steadily: the first objection (the page on Ana for 2.5 s,
        // Ana's own label heard 1.7 s before) and Sam's answer are named by
        // their rows, after Sam's proven voice.
        for (const i of [1, 2]) {
            assert.deepEqual(recordedFor(replies[i]), { name: SAM, linked: true });
            assert.equal(rows[i][0], `${SAM} (spk_0)`);
        }
    });

    for (const diarize of [true, false]) {
        it(`attributes a reply written as rows under two names to the name shown for most of it, unlinked (voice separation ${diarize ? 'on' : 'off'})`, async () => {
            writer.setDiarization(diarize);
            service.rosterTimeline.record(0, SAM);
            // The page changes a third of the way into a result whose label
            // is not proven (or not read), so it is cut into a row for each name.
            service.rosterTimeline.record(1.8, ANA);
            const { rows, heard: replies } = await transcribe([
                finalResult('m1', [['yes go ahead LMA, I consent.', 1.0, 3.4, '0']]),
            ]);
            assert.deepEqual(new Set(rows.map(([speaker]) => bare(speaker))), new Set([SAM, ANA]));
            assert.equal(replies.length, 1);
            // Ana was shown for most of it, and one of its rows is hers.
            assert.deepEqual(recordedFor(replies[0]), { name: ANA, linked: false });
            assert.equal(replies[0].line, undefined);
        });
    }

    it('attributes a reply to nobody when none of its rows is named after the name shown for most of it', () => {
        const line = (segmentId: string, speaker: string) => ({ segmentId, channel: 'REMOTE', speaker });
        // Two rows named by proven voices, while the page showed somebody else throughout.
        const rows = [line('r1-r0', `${SAM} (spk_0)`), line('r1-r1', `Priya Patel (spk_2)`)];
        assert.deepEqual(spokenReplyAttribution(rows, ANA), { speaker: null });
        assert.deepEqual(spokenReplyAttribution(rows, SAM), { speaker: SAM });
        // One speaker's rows: theirs, linked to the first.
        assert.deepEqual(spokenReplyAttribution([rows[0]], ANA), { speaker: SAM, line: rows[0] });
        // Rows of one name, with and without the voice id: that name's, unlinked.
        assert.deepEqual(spokenReplyAttribution([rows[0], line('r1-r1', SAM)], ANA), { speaker: SAM });
        // No rows written: the name shown, as before rows were read.
        assert.deepEqual(spokenReplyAttribution([], ANA), { speaker: ANA });
        assert.deepEqual(spokenReplyAttribution([], undefined), { speaker: null });
    });

    it("names a one-row reply after its row even when the page held someone else steadily", () => {
        const line = (segmentId: string, speaker: string) => ({ segmentId, channel: 'REMOTE', speaker });
        // A row named by captions or by an enrolled voice, while the page held Ana:
        // the record takes the row's name and is linked to it, never the page's.
        const enrolled = line('r2-r0', 'Priya Patel');
        assert.deepEqual(spokenReplyAttribution([enrolled], SAM, ANA), { speaker: 'Priya Patel', line: enrolled });
        const proven = line('r3-r0', `${SAM} (spk_0)`);
        assert.deepEqual(spokenReplyAttribution([proven], SAM, ANA), { speaker: SAM, line: proven });
        // Rows under several names: the steady name when one row is theirs, else as before.
        const mixed = [line('r4-r0', `${SAM} (spk_0)`), line('r4-r1', ANA)];
        assert.deepEqual(spokenReplyAttribution(mixed, SAM, ANA), { speaker: ANA });
        assert.deepEqual(spokenReplyAttribution(mixed, SAM, 'Priya Patel'), { speaker: SAM });
        // No rows: the steady name, else the name shown.
        assert.deepEqual(spokenReplyAttribution([], SAM, ANA), { speaker: ANA });
    });
});

describe('on the on-demand engine, a spoken reply is attributed as its row is named', () => {
    const final = (id: string, startSec: number, endSec: number, speaker: string): void =>
        service.handleMeetingAsrSegment({
            segmentId: id,
            startSec,
            endSec,
            text: 'LMA, I object.',
            isPartial: false,
            speaker,
            session: 'r0-g0',
        });

    it('with the same steady-page rule and the same name in the consent flow', async () => {
        service.rosterTimeline.record(0, SAM);
        for (let t = 0; t < 30; t += 6) final(`o${t}`, t, t + 5, 'spk_0');
        service.rosterTimeline.record(31.0, ANA);
        heard.length = 0;
        sent.length = 0;
        final('x2', 40.1, 41.7, 'spk_0');
        await new Promise((resolve) => setImmediate(resolve));
        const row = sent.filter((r) => r.EventType === 'ADD_TRANSCRIPT_SEGMENT').pop();
        assert.equal(row?.Speaker, ANA);
        assert.equal(heard.length, 1);
        assert.deepEqual(recordedFor(heard[0]), { name: ANA, linked: true });
    });
});

describe('a short reply just after the VP has spoken', () => {
    for (const viaSdk of [false, true]) it(`keeps its proven voice's name when the page showed the VP${viaSdk ? ' (Zoom Meeting SDK)' : ''}`, async () => {
        service.rosterTimeline.record(0, SAM);
        const final = (id: string, startSec: number, endSec: number, speaker: string): void =>
            service.handleMeetingAsrSegment({
                segmentId: id,
                startSec,
                endSec,
                text: 'LMA, I consent.',
                isPartial: false,
                speaker,
                session: 'r0-g0',
            });
        for (let t = 0; t < 30; t += 6) final(`o${t}`, t, t + 5, 'spk_0');
        service.rosterTimeline.record(30, ANA);
        for (let t = 30; t < 40; t += 5) final(`a${t}`, t, t + 4.5, 'spk_1');
        // The VP speaks from 40 s to 46 s (its own voice is on its own session),
        // then Sam replies briefly before the page switches to him. The
        // Zoom Meeting SDK join reports the VP shown through
        // noteOwnIdentityShown, the other joins through speakerChange.
        if (viaSdk) {
            service.sessionAudioBytes = 40 * 16000 * 2;
            service.noteOwnIdentityShown();
            assert.equal(service.rosterTimeline.steadySpeaker(41), undefined);
        } else {
            service.rosterTimeline.record(40, 'LMA (user@example.com)');
        }
        heard.length = 0;
        sent.length = 0;
        final('s1', 46.5, 48.0, 'spk_0');
        await new Promise((resolve) => setImmediate(resolve));
        const row = sent.filter((r) => r.EventType === 'ADD_TRANSCRIPT_SEGMENT').pop();
        assert.equal(row?.Speaker, `${SAM} (spk_0)`);
        assert.deepEqual(recordedFor(heard[0]), { name: SAM, linked: true });
    });
});

describe('a reply the page held steadily', () => {
    it('is named by the page; one it did not hold steadily is named by its row', () => {
        const line = (speaker: string) => ({ segmentId: 'r1-r0', channel: 'REMOTE', speaker });
        // Held steadily: the page's name, linked where the row agrees.
        assert.deepEqual(spokenReplyAttribution([line(ANA)], SAM, ANA), { speaker: ANA, line: line(ANA) });
        assert.deepEqual(spokenReplyAttribution([line(ANA), line(SAM)], SAM, ANA), { speaker: ANA });
        // Not held steadily: the row's name, as before.
        assert.deepEqual(spokenReplyAttribution([line(`${SAM} (spk_0)`)], ANA, undefined), {
            speaker: SAM,
            line: line(`${SAM} (spk_0)`),
        });
    });
});

describe('the name a reply is attributed to from its row', () => {
    it("is the row's speaker without the voice id, or nobody with no row", () => {
        const line = (speaker: string) => ({ segmentId: 'r1-r0', channel: 'REMOTE', speaker });
        assert.equal(spokenReplySpeaker(line(`${ANA} (spk_0)`)), ANA);
        assert.equal(spokenReplySpeaker(line(` ${ANA} `)), ANA);
        // A placeholder is passed on; the consent flow treats it as nobody.
        assert.equal(spokenReplySpeaker(line('Unknown (spk_1)')), 'Unknown');
        assert.equal(spokenReplySpeaker(line('  ')), null);
        assert.equal(spokenReplySpeaker(undefined), null);
    });
});
