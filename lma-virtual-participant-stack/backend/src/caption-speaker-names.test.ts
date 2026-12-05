/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Caption evidence through both engines' real row paths: the on-demand engine's
 * row handler in the transcription service, and the Amazon Transcribe path in
 * the Kinesis writer. Only `sendRecord` is stubbed. The caption log is fed the
 * way caption-runtime.ts feeds it from the page.
 *
 * The page indicator here shows the wrong person throughout, which is the case
 * the captions are for: without them every row is named after it.
 */
import { strict as assert } from 'node:assert';
import { beforeEach, describe, it } from 'node:test';

process.env.LOCAL_TEST = 'true';
delete process.env.CALL_DATA_STREAM_NAME;
process.env.ASR_ROSTER_LAG_SECONDS = '0';

// eslint-disable-next-line import/first
import type { AsrSegment } from './asr-microvm-client.js';
// eslint-disable-next-line import/first
import { meetingCaptions } from './caption-naming.js';
// eslint-disable-next-line import/first
import { kinesisStreamManager } from './kinesis-stream.js';
// eslint-disable-next-line import/first
import { RosterTimeline } from './roster-timeline.js';
// eslint-disable-next-line import/first
import { transcriptionService } from './scribe.js';

type Row = { EventType: string; SegmentId?: string; Speaker?: string; IsPartial?: boolean; Transcript?: string };

const service = transcriptionService as unknown as {
    rosterTimeline: RosterTimeline;
    handleMeetingAsrSegment: (segment: AsrSegment) => void;
    speakerFusionSession: string | undefined;
};
const writer = kinesisStreamManager as unknown as {
    sendRecord: (record: Row) => Promise<void>;
    setDiarization: (on: boolean) => void;
    setRosterLookup: (lookup: ((start: number, end: number) => string | undefined) | null) => void;
    setRosterCoverage: (coverage: ((start: number, end: number) => Iterable<[string, number]>) | null) => void;
    sendTranscriptSegment: (speaker: string, result: unknown, offset?: number) => Promise<number>;
};

const SENTENCES = [
    'we should ship the release on thursday after the review',
    'the dashboard numbers look better than last quarter',
    'can somebody send me the notes from the design meeting',
    'i think the migration plan needs one more week of testing',
];

const sent: Row[] = [];
let line = 0;
/** A caption line by `speaker` shown over [at, at + 4]. */
const caption = (speaker: string, text: string, at: number) => {
    const key = `test:${(line += 1)}`;
    meetingCaptions.note(key, speaker, text, at);
    meetingCaptions.note(key, speaker, text, at + 4);
};

beforeEach(() => {
    sent.length = 0;
    meetingCaptions.clear();
    writer.sendRecord = async (record: Row) => {
        sent.push(record);
    };
    // The page shows Bob for the whole meeting.
    const timeline = new RosterTimeline(['LMA (user@example.com)']);
    timeline.record(0, 'Bob Strahan');
    service.rosterTimeline = timeline;
    service.speakerFusionSession = undefined;
    writer.setDiarization(true);
    writer.setRosterLookup((start, end) => timeline.speakerFor(start, end, 0));
    writer.setRosterCoverage((start, end) => timeline.coverage(start, end, 0));
});

describe('on the on-demand engine', () => {
    let counter = 0;
    const row = async (text: string, at: number, isPartial = false, session = 'r0-g0'): Promise<string> => {
        counter += 1;
        service.handleMeetingAsrSegment({
            segmentId: `vp-remote-${session}-s${counter}`,
            startSec: at,
            endSec: at + 4,
            text,
            isPartial,
            speaker: 'spk_0',
            session,
        });
        await new Promise((resolve) => setImmediate(resolve));
        return sent[sent.length - 1]?.Speaker ?? '';
    };

    it('names the voice from the captions after two matched lines, and its live rows too', async () => {
        SENTENCES.forEach((text, i) => caption('Ana Ruiz', text, i * 10));
        assert.equal(await row(SENTENCES[0], 0), 'Bob Strahan (spk_0)', 'one line is not enough');
        assert.equal(await row(SENTENCES[1], 10), 'Ana Ruiz (spk_0)');
        assert.equal(await row('i think the', 30, true), 'Ana Ruiz (spk_0)', 'a partial takes the name at once');
        assert.equal(await row(SENTENCES[3], 30), 'Ana Ruiz (spk_0)');
    });

    it('names rows as before when there are no captions', async () => {
        for (let i = 0; i < 4; i += 1) assert.equal(await row(SENTENCES[i], i * 10), 'Bob Strahan (spk_0)');
    });

    it('starts the evidence again with a new engine session, whose voice ids are new', async () => {
        SENTENCES.forEach((text, i) => caption('Ana Ruiz', text, i * 10));
        await row(SENTENCES[0], 0);
        assert.equal(await row(SENTENCES[1], 10), 'Ana Ruiz (spk_0)');
        assert.equal(await row(SENTENCES[2], 20, false, 'r1-g0'), 'Bob Strahan (spk_0)');
    });
});

describe('on Amazon Transcribe', () => {
    /** A final result of one voice saying `text`, a word every 0.4 s from `from`. */
    const result = (id: string, text: string, from: number, label = '0') => {
        const items = text.split(' ').map((word, i) => ({
            Content: word,
            Type: 'pronunciation',
            StartTime: from + i * 0.4,
            EndTime: from + i * 0.4 + 0.35,
            Speaker: label,
        }));
        return { IsPartial: false, ResultId: id, Alternatives: [{ Items: items, Transcript: text }] };
    };
    const emit = async (id: string, text: string, from: number): Promise<string[]> => {
        sent.length = 0;
        await writer.sendTranscriptSegment('Bob Strahan', result(id, text, from));
        return sent.filter((r) => r.EventType === 'ADD_TRANSCRIPT_SEGMENT').map((r) => r.Speaker ?? '');
    };

    it('names the voice from the captions after two matched lines', async () => {
        writer.setDiarization(true); // a new meeting: a new vote and new evidence
        SENTENCES.forEach((text, i) => caption('Ana Ruiz', text, i * 10));
        assert.deepEqual(await emit('T0', SENTENCES[0], 0), ['Bob Strahan (spk_0)']);
        assert.deepEqual(await emit('T1', SENTENCES[1], 10), ['Ana Ruiz (spk_0)']);
        assert.deepEqual(await emit('T2', SENTENCES[2], 20), ['Ana Ruiz (spk_0)']);
    });

    it('counts a final processed twice once', async () => {
        writer.setDiarization(true);
        SENTENCES.forEach((text, i) => caption('Ana Ruiz', text, i * 10));
        await emit('D0', SENTENCES[0], 0);
        assert.deepEqual(await emit('D0', SENTENCES[0], 0), ['Bob Strahan (spk_0)'], 'the same row is not a second match');
        assert.deepEqual(await emit('D1', SENTENCES[1], 10), ['Ana Ruiz (spk_0)']);
    });

    it('names rows as before when there are no captions', async () => {
        writer.setDiarization(true);
        for (let i = 0; i < 3; i += 1) assert.deepEqual(await emit(`N${i}`, SENTENCES[i], i * 10), ['Bob Strahan (spk_0)']);
    });

    it('never writes caption text into the transcript', async () => {
        writer.setDiarization(true);
        caption('Ana Ruiz', 'a caption only line that nobody transcribed', 0);
        caption('Ana Ruiz', SENTENCES[0], 0);
        await emit('C0', SENTENCES[0], 0);
        assert.deepEqual(sent.filter((r) => r.EventType === 'ADD_TRANSCRIPT_SEGMENT').map((r) => r.Transcript), [SENTENCES[0]]);
    });
});
