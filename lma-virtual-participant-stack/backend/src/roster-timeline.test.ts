/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { RosterTimeline } from './roster-timeline.js';

const VP = 'LMA (user@example.com)';

test('nothing recorded, or nothing before the row, is Unknown', () => {
    const timeline = new RosterTimeline([VP]);
    assert.equal(timeline.speakerAt(3), 'Unknown');
    timeline.record(5, 'A');
    assert.equal(timeline.speakerAt(4.9), 'Unknown');
});

test('a row is attributed to the speaker active at its start, boundaries inclusive', () => {
    const timeline = new RosterTimeline([VP]);
    timeline.record(0, 'A');
    timeline.record(5, 'B');
    timeline.record(9, 'A');
    assert.deepEqual([4.9, 5, 8.99, 9, 100].map((t) => timeline.speakerAt(t)), ['A', 'B', 'B', 'A', 'A']);
});

test("the VP's own identities are never recorded, so humans talking over it keep their name", () => {
    const timeline = new RosterTimeline([VP, '  ', 'LMA']);
    timeline.record(0, 'A');
    timeline.record(5, VP);
    timeline.record(6, 'none');
    timeline.record(8, 'B');
    assert.equal(timeline.speakerAt(6), 'A');
    assert.equal(timeline.speakerAt(9), 'B');
    const onlyVp = new RosterTimeline([VP]);
    onlyVp.record(1, VP);
    assert.equal(onlyVp.speakerAt(2), 'Unknown');
});

test('equal times keep the latest entry; a step back in the clock is clamped forward', () => {
    const timeline = new RosterTimeline([]);
    timeline.record(5, 'A');
    timeline.record(5, 'B');
    assert.equal(timeline.speakerAt(5), 'B');
    timeline.record(3, 'C');
    assert.equal(timeline.speakerAt(4), 'Unknown');
    assert.equal(timeline.speakerAt(5), 'C');
});

test('a row takes the speaker covering most of it once late stamps are moved back by the lag', () => {
    const timeline = new RosterTimeline(['LMA']);
    timeline.record(0, 'Alice');
    timeline.record(12.5, 'Bob');
    assert.equal(timeline.speakerFor(10.0, 14.0, 0), 'Alice');
    assert.equal(timeline.speakerFor(10.0, 14.0, 2.0), 'Bob');
    assert.equal(timeline.speakerFor(2.0, 8.0, 2.0), 'Alice');
});

test('a short reply reported late is still named after the person who gave it', () => {
    const timeline = new RosterTimeline(['LMA']);
    timeline.record(0, 'Alice');
    timeline.record(12.5, 'Bob');
    timeline.record(13.5, 'Alice');
    assert.equal(timeline.speakerAt(10.0), 'Alice');
    assert.equal(timeline.speakerFor(10.0, 11.0, 2.0), 'Bob');
});

test('overlap attribution has the same edges as the start-time lookup', () => {
    const timeline = new RosterTimeline(['LMA']);
    assert.equal(timeline.speakerFor(1, 2, 2), 'Unknown');
    timeline.record(5, 'Alice');
    assert.equal(timeline.speakerFor(0, 1, 0), 'Alice');
    timeline.record(6, 'LMA');
    assert.equal(timeline.speakerFor(5, 9, 0), 'Alice');
});

test('the participant shown at a point, and since when, for the steady-page check', () => {
    const timeline = new RosterTimeline([VP]);
    assert.equal(timeline.steadySpeaker(3), undefined, 'nobody before the first report');
    timeline.record(5, 'A');
    timeline.record(9, 'B');
    assert.deepEqual(timeline.steadySpeaker(8), { name: 'A', sinceSec: 5 });
    // A report exactly at the point is not yet in effect there.
    assert.deepEqual(timeline.steadySpeaker(9), { name: 'A', sinceSec: 5 });
    assert.deepEqual(timeline.steadySpeaker(12), { name: 'B', sinceSec: 9 });
    // Moved back by the lag, as every other lookup is.
    assert.deepEqual(timeline.steadySpeaker(8.5, 1), { name: 'B', sinceSec: 8 });
    // A repeated report of the same name is a new one: time shown is never overstated.
    timeline.record(20, 'B');
    assert.deepEqual(timeline.steadySpeaker(21), { name: 'B', sinceSec: 20 });
    // The VP shown, or nobody, is no participant shown, though naming carries B over.
    timeline.record(30, VP);
    assert.equal(timeline.speakerAt(31), 'B');
    assert.equal(timeline.steadySpeaker(31), undefined);
    assert.deepEqual(timeline.steadySpeaker(30), { name: 'B', sinceSec: 20 });
    timeline.record(35, 'B');
    assert.deepEqual(timeline.steadySpeaker(36), { name: 'B', sinceSec: 35 });
    timeline.record(40, 'none');
    assert.equal(timeline.steadySpeaker(41), undefined);
    assert.deepEqual(timeline.steadySpeaker(37, 2), { name: 'B', sinceSec: 33 });
    assert.equal(timeline.steadySpeaker(38.5, 2), undefined, 'moved back by the lag too');
});
