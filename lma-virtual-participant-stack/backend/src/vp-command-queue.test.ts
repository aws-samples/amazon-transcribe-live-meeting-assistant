/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Virtual Participant's browser command queue (vp-command-queue.ts) and the
 * MCP command handler that runs what it reads.
 *
 * What has to hold: the queue is named as the meeting assistant names it
 * (lma_realtime/vp_commands.py: 16 hex characters of SHA-256(CallId)); each
 * command runs once, in sequence order, and is deleted; a stale or unreadable
 * item is deleted without running; a failed read or delete never throws and
 * never runs a command twice; the DynamoDB requests read and delete only the
 * meeting's own partition.
 */
import { strict as assert } from 'node:assert';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { DeleteItemCommand, QueryCommand } from '@aws-sdk/client-dynamodb';
import { MCPCommandHandler } from './mcp-command-handler.js';
import {
    DynamoCommandStore,
    VpCommandQueue,
    callIdHash,
    queuePartition,
    type CommandStore,
    type QueuedItem,
    type VpCommand,
} from './vp-command-queue.js';

const CALL = 'Design review - 2026-12-24';
const NOW_MS = 1_800_000_000_000;

class FakeStore implements CommandStore {
    items = new Map<string, QueuedItem>();
    removed: string[] = [];
    reads = 0;
    partitions = new Set<string>();
    failReads = 0;
    failRemoves = 0;
    /** Items an eventually consistent read still returns after their deletion. */
    ghosts = new Map<string, QueuedItem>();

    add(seq: string, command: unknown, createdAt = NOW_MS / 1000): void {
        this.items.set(seq, { seq, createdAt, command: typeof command === 'string' ? command : JSON.stringify(command) });
    }

    async pending(partition: string): Promise<QueuedItem[]> {
        this.reads += 1;
        this.partitions.add(partition);
        if (this.failReads > 0) {
            this.failReads -= 1;
            throw new Error('throttled');
        }
        return [...this.items.values(), ...this.ghosts.values()].reverse();
    }

    async remove(partition: string, seq: string): Promise<void> {
        this.partitions.add(partition);
        if (this.failRemoves > 0) {
            this.failRemoves -= 1;
            throw new Error('throttled');
        }
        const item = this.items.get(seq);
        if (item) this.ghosts.set(seq, item);
        this.items.delete(seq);
        this.removed.push(seq);
    }
}

const command = (id: string, toolName = 'new_page'): VpCommand => ({
    commandId: id,
    toolName,
    arguments: JSON.stringify({ url: `https://example.com/${id}` }),
    CallId: CALL,
});

const queueWith = (store: FakeStore, ran: VpCommand[], handle?: (c: VpCommand) => Promise<void>) =>
    new VpCommandQueue({
        callId: CALL,
        store,
        now: () => NOW_MS,
        handle: handle ?? (async (c) => void ran.push(c)),
    });

test('the queue is named as the meeting assistant names it', () => {
    const expected = createHash('sha256').update(CALL).digest('hex').substring(0, 16);
    assert.equal(callIdHash(CALL), expected);
    assert.equal(queuePartition(CALL), `vpcmd#${expected}`);
});

test('each command runs once, in sequence order, and is deleted', async () => {
    const store = new FakeStore();
    store.add('0001800000000000-aaaaaa-000001', command('b'));
    store.add('0001800000000000-aaaaaa-000000', command('a'));
    const ran: VpCommand[] = [];
    const queue = queueWith(store, ran);
    assert.equal(await queue.pollOnce(), 2);
    assert.deepEqual(ran.map((c) => c.commandId), ['a', 'b']);
    assert.deepEqual(store.removed, ['0001800000000000-aaaaaa-000000', '0001800000000000-aaaaaa-000001']);
    // The deleted items are still returned by the next read: not run again.
    assert.equal(await queue.pollOnce(), 0);
    assert.equal(ran.length, 2);
    assert.deepEqual([...store.partitions], [queuePartition(CALL)]);
});

test('a stale or unreadable item is deleted without running', async () => {
    const store = new FakeStore();
    store.add('s1', command('old'), NOW_MS / 1000 - 61);
    store.add('s2', 'not json');
    store.add('s3', { no: 'tool' });
    const ran: VpCommand[] = [];
    assert.equal(await queueWith(store, ran).pollOnce(), 0);
    assert.equal(ran.length, 0);
    assert.deepEqual(store.removed.sort(), ['s1', 's2', 's3']);
});

test('a command naming a tool the assistant does not offer is deleted without running', async () => {
    const store = new FakeStore();
    store.add('t1', command('other', 'evaluate_script'));
    store.add('t2', command('shot', 'take_screenshot'));
    const ran: VpCommand[] = [];
    assert.equal(await queueWith(store, ran).pollOnce(), 1);
    assert.deepEqual(ran.map((c) => c.toolName), ['take_screenshot']);
    assert.deepEqual(store.removed.sort(), ['t1', 't2']);
});

test('a failed read never throws and the next read runs the command', async () => {
    const store = new FakeStore();
    store.add('s1', command('a'));
    store.failReads = 1;
    const ran: VpCommand[] = [];
    const queue = queueWith(store, ran);
    assert.equal(await queue.pollOnce(), 0);
    assert.equal(await queue.pollOnce(), 1);
});

test('a failed delete does not run the command again', async () => {
    const store = new FakeStore();
    store.add('s1', command('a'));
    store.failRemoves = 1;
    const ran: VpCommand[] = [];
    const queue = queueWith(store, ran);
    await queue.pollOnce();
    await queue.pollOnce();
    assert.equal(ran.length, 1);
});

test('a command that fails is still deleted, and the next one runs', async () => {
    const store = new FakeStore();
    store.add('s1', command('a'));
    store.add('s2', command('b'));
    const ran: VpCommand[] = [];
    const queue = queueWith(store, ran, async (c) => {
        ran.push(c);
        if (c.commandId === 'a') throw new Error('page gone');
    });
    await queue.pollOnce();
    assert.deepEqual(ran.map((c) => c.commandId), ['a', 'b']);
    assert.deepEqual(store.removed, ['s1', 's2']);
});

test('started, the queue is read repeatedly until stopped', async () => {
    const store = new FakeStore();
    const queue = new VpCommandQueue({ callId: CALL, store, intervalMs: 5, handle: async () => {} });
    queue.start();
    await new Promise((resolve) => setTimeout(resolve, 60));
    queue.stop();
    const reads = store.reads;
    assert.ok(reads >= 3, `read ${reads} times`);
    await new Promise((resolve) => setTimeout(resolve, 30));
    assert.equal(store.reads, reads);
    assert.equal(queue.isRunning(), false);
});

test('the DynamoDB store reads and deletes only the meeting partition', async () => {
    const sent: any[] = [];
    const client = {
        send: async (request: any) => {
            sent.push(request);
            if (request instanceof QueryCommand) {
                return {
                    Items: [
                        {
                            SK: { S: '0001800000000000-aaaaaa-000000' },
                            CreatedAt: { N: '1800000000' },
                            Command: { S: JSON.stringify(command('a')) },
                        },
                    ],
                };
            }
            return {};
        },
    };
    const store = new DynamoCommandStore('realtime-table', client as any);
    const items = await store.pending(queuePartition(CALL));
    assert.deepEqual(items, [
        { seq: '0001800000000000-aaaaaa-000000', createdAt: 1800000000, command: JSON.stringify(command('a')) },
    ]);
    await store.remove(queuePartition(CALL), '0001800000000000-aaaaaa-000000');
    assert.ok(sent[0] instanceof QueryCommand);
    assert.equal(sent[0].input.TableName, 'realtime-table');
    assert.deepEqual(sent[0].input.ExpressionAttributeValues, { ':pk': { S: queuePartition(CALL) } });
    assert.ok(sent[1] instanceof DeleteItemCommand);
    assert.deepEqual(sent[1].input.Key, {
        PK: { S: queuePartition(CALL) },
        SK: { S: '0001800000000000-aaaaaa-000000' },
    });
});

test('the MCP command handler runs a queued command with the MCP client', async () => {
    const store = new FakeStore();
    store.add('s1', command('a'));
    const calls: any[] = [];
    const handler = new MCPCommandHandler('vp-1', CALL, { store });
    handler.setMcpClient({ callTool: (async (request: any) => (calls.push(request), {})) as any, close: async () => {} });
    const queue = handler.startQueue();
    queue.stop();
    await queue.pollOnce();
    assert.deepEqual(calls, [{ name: 'new_page', arguments: { url: 'https://example.com/a' } }]);
    await handler.stop();
});

test('without a command table the handler is not configured', () => {
    const saved = process.env.REALTIME_TABLE;
    delete process.env.REALTIME_TABLE;
    try {
        assert.equal(new MCPCommandHandler('vp-1', CALL).isConfigured(), false);
        assert.equal(new MCPCommandHandler('vp-1', CALL, { commandTable: 't' }).isConfigured(), true);
    } finally {
        if (saved !== undefined) process.env.REALTIME_TABLE = saved;
    }
});
