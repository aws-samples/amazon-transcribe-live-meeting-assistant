/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A START that creates a meeting claims the file name of the meeting's stored
 * files, and is refused when another meeting holds it. The table is a map
 * behind the same conditional put the task makes.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { decideMeetingAccess, MEETING_NAME_IN_USE_MESSAGE, withStorageNameClaim } from './meeting-session';
import type { MeetingAccess } from './meeting-session';
import { claimStorageName, meetingStorageName, storageNameItem, storageNameKey } from './storage-name';
import type { ConditionalPut } from './storage-name';
import { posixifyFilename } from '../utils/common';
import { setMeteringRetentionDays } from '../metering';

const ANA = { username: 'ana', groups: ['User'] };

/** A table of file-name rows, with the condition the task's PutItem carries. */
const tableOf = (rows: Map<string, string> = new Map()): { rows: Map<string, string>; put: ConditionalPut } => ({
    rows,
    put: async ({ key, callId }) => {
        const held = rows.get(key.PK);
        if (held !== undefined && held !== callId) {
            return false;
        }
        rows.set(key.PK, callId);
        return true;
    },
});

const startNew = async (callId: string, put: ConditionalPut): Promise<MeetingAccess> =>
    withStorageNameClaim(decideMeetingAccess(null, ANA, undefined), () => claimStorageName(callId, put));

test('the file name is the one the stored files are named with', () => {
    for (const callId of ['Stream Audio - 2026-12-05-10:00:00.123', '__a b__', 'plain.id', 'x/y\\z']) {
        assert.equal(meetingStorageName(callId), posixifyFilename(callId));
    }
    assert.equal(meetingStorageName('Stream Audio - 2026-12-05-10:00:00.123'), 'Stream_Audio___2026_12_05_10_00_00.123');
    assert.deepEqual(storageNameKey('a b'), { PK: 'sn#a_b', SK: 'sn#a_b' });
});

test('a file name counts characters as code points, as the Lambda functions do', () => {
    // One "_" for a character outside the Basic Multilingual Plane, as Python's re gives.
    assert.equal(posixifyFilename('a\u{1F600}b'), 'a_b');
    assert.equal(meetingStorageName('a\u{1F600}b'), 'a_b');
});

test('a new meeting whose file name another meeting holds is not created', async () => {
    const { rows, put } = tableOf();
    const first = await startNew('Weekly - 2026-12-05-10:00:00.123', put);
    assert.equal(first.kind, 'new');
    // A different CallId with the same file name.
    const second = await startNew('Weekly___2026_12_05_10_00_00.123', put);
    assert.deepEqual(second, {
        kind: 'refuse',
        code: 'MEETING_NOT_OWNED',
        message: MEETING_NAME_IN_USE_MESSAGE,
    });
    assert.equal(rows.get('sn#Weekly___2026_12_05_10_00_00.123'), 'Weekly - 2026-12-05-10:00:00.123');
});

test('a new meeting is created when its file name is free or already its own', async () => {
    const { rows, put } = tableOf();
    assert.equal((await startNew('m 1', put)).kind, 'new');
    // A reconnect of the same meeting before its record exists.
    assert.equal((await startNew('m 1', put)).kind, 'new');
    assert.deepEqual([...rows], [['sn#m_1', 'm 1']]);
});

test('a START that adds to an existing meeting claims nothing', async () => {
    let claims = 0;
    const access = await withStorageNameClaim({ kind: 'append', offsetSeconds: 0 }, async () => {
        claims += 1;
        return 'taken';
    });
    assert.deepEqual(access, { kind: 'append', offsetSeconds: 0 });
    assert.equal(claims, 0);
});

test('a refused START claims nothing', async () => {
    let claims = 0;
    const refused = decideMeetingAccess(null, { groups: [] }, undefined);
    const access = await withStorageNameClaim(refused, async () => {
        claims += 1;
        return 'claimed';
    });
    assert.equal(access.kind, 'refuse');
    assert.equal(claims, 0);
});

test('a new meeting whose file name could not be claimed is refused as not checked', async () => {
    const errors: unknown[] = [];
    const access = await withStorageNameClaim(
        decideMeetingAccess(null, ANA, undefined),
        async () => {
            throw new Error('throttled');
        },
        (error) => errors.push(error)
    );
    assert.equal(access.kind === 'refuse' && access.code, 'MEETING_NOT_CHECKED');
    assert.equal(errors.length, 1);
});

test('without a meeting table a new meeting is created as before', async () => {
    const access = await withStorageNameClaim(decideMeetingAccess(null, ANA, undefined), undefined);
    assert.equal(access.kind, 'new');
});

test('a claimed file name expires when a meeting record created now would', () => {
    const now = Date.UTC(2026, 11, 5);
    assert.deepEqual(storageNameItem(storageNameKey('m 1'), 'm 1', now, 90), {
        PK: { S: 'sn#m_1' },
        SK: { S: 'sn#m_1' },
        CallId: { S: 'm 1' },
        ExpiresAfter: { N: String(now / 1000 + 90 * 86400) },
    });
    for (const days of [undefined, 0, Number.NaN]) {
        assert.equal(storageNameItem(storageNameKey('m 1'), 'm 1', now, days)['ExpiresAfter'], undefined);
    }
});

test('a claimed file name follows the Retention setting, not only the stack parameter', () => {
    const before = process.env['METERING_EXPIRATION_DAYS'];
    process.env['METERING_EXPIRATION_DAYS'] = '90';
    try {
        // As getSessionSettings sets it from Days to keep meeting records at START.
        setMeteringRetentionDays(30);
        const now = Date.now();
        const item = storageNameItem(storageNameKey('m 1'), 'm 1', now);
        assert.equal(item['ExpiresAfter']?.N, String(Math.floor(now / 1000 + 30 * 86400)));
    } finally {
        setMeteringRetentionDays(undefined);
        if (before === undefined) {
            delete process.env['METERING_EXPIRATION_DAYS'];
        } else {
            process.env['METERING_EXPIRATION_DAYS'] = before;
        }
    }
});
