/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/** entrypoint.sh's writes to this task's own Virtual Participant record (vp-record.ts). */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { bootingUpdate, run, vncCredentialUpdate } from './vp-record.js';

const ENV = { VP_TABLE_NAME: 'vp-table', VIRTUAL_PARTICIPANT_ID: 'vp-1' };

function recorder(fail = false) {
    const sent: any[] = [];
    return {
        sent,
        client: {
            send: async (command: any) => {
                sent.push(command.input);
                if (fail) throw new Error('ConditionalCheckFailedException');
                return {};
            },
        },
    };
}

test('booting sets BOOTING on this record only while it has no outcome', async () => {
    const { sent, client } = recorder();
    assert.equal(await run('booting', ENV, () => '', client), 0);
    assert.equal(sent.length, 1);
    const input = sent[0];
    assert.equal(input.TableName, 'vp-table');
    assert.deepEqual(input.Key, { id: { S: 'vp-1' } });
    assert.equal(input.UpdateExpression, 'SET #s = :s, updatedAt = :u');
    assert.equal(input.ExpressionAttributeValues[':s'].S, 'BOOTING');
    assert.match(input.ConditionExpression, /^attribute_exists\(id\) AND NOT \(#s IN \(/);
    for (const status of ['FAILED', 'COMPLETED', 'ENDED', 'CANCELLED']) {
        assert.ok(
            Object.values(input.ExpressionAttributeValues).some((v: any) => v.S === status),
            `${status} is one of the statuses the write leaves alone`,
        );
    }
});

test('booting timestamps the write in ISO 8601 UTC', () => {
    const input = bootingUpdate({ tableName: 't', vpId: 'v' }, new Date('2026-12-28T22:00:00.000Z'));
    assert.equal(input.ExpressionAttributeValues?.[':u'].S, '2026-12-28T22:00:00.000Z');
});

test('vnc-credential publishes the credential read from standard input on this record', async () => {
    const { sent, client } = recorder();
    assert.equal(await run('vnc-credential', ENV, () => 'aB3dE5gH\n', client), 0);
    assert.deepEqual(sent, [vncCredentialUpdate({ tableName: 'vp-table', vpId: 'vp-1' }, 'aB3dE5gH')]);
    assert.equal(sent[0].UpdateExpression, 'SET vncPassword = :p');
    assert.deepEqual(sent[0].ExpressionAttributeValues, { ':p': { S: 'aB3dE5gH' } });
});

test('vnc-credential writes nothing for an empty credential', async () => {
    const { sent, client } = recorder();
    assert.equal(await run('vnc-credential', ENV, () => '', client), 1);
    assert.equal(sent.length, 0);
});

test('a failed write is reported in the exit status', async () => {
    const { client } = recorder(true);
    assert.equal(await run('booting', ENV, () => '', client), 1);
    assert.equal(await run('vnc-credential', ENV, () => 'aB3dE5gH', client), 1);
});

test('nothing is written without a record to write to', async () => {
    const { sent, client } = recorder();
    assert.equal(await run('booting', { VP_TABLE_NAME: 'vp-table' }, () => '', client), 1);
    assert.equal(await run('vnc-credential', { VIRTUAL_PARTICIPANT_ID: 'vp-1' }, () => 'x', client), 1);
    assert.equal(sent.length, 0);
});

test('an unknown command is a usage error', async () => {
    const { sent, client } = recorder();
    assert.equal(await run('delete', ENV, () => '', client), 2);
    assert.equal(await run(undefined, ENV, () => '', client), 2);
    assert.equal(sent.length, 0);
});
