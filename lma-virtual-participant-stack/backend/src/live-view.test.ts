/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/** The live view's x11vnc remote-control commands (live-view.ts), against a recorded runner. */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { x11vncLiveView } from './live-view.js';

function recorded(fail = false): { calls: string[][]; run: (file: string, args: string[]) => Promise<void> } {
    const calls: string[][] = [];
    return {
        calls,
        run: async (file, args) => {
            calls.push([file, ...args]);
            if (fail) throw new Error('x11vnc is not running');
        },
    };
}

test('holding refuses new viewers before it disconnects the connected ones', async () => {
    const runner = recorded();
    await x11vncLiveView(':99', runner.run).hold();
    assert.deepEqual(runner.calls, [
        ['x11vnc', '-display', ':99', '-sync', '-remote', 'deny'],
        ['x11vnc', '-display', ':99', '-sync', '-remote', 'disconnect:all'],
    ]);
});

test('allowing admits viewers again', async () => {
    const runner = recorded();
    await x11vncLiveView(':42', runner.run).allow();
    assert.deepEqual(runner.calls, [['x11vnc', '-display', ':42', '-sync', '-remote', 'nodeny']]);
});

test('a hold that cannot reach the server rejects, for the flow to log', async () => {
    const runner = recorded(true);
    await assert.rejects(x11vncLiveView(':99', runner.run).hold(), /not running/);
    assert.equal(runner.calls.length, 1, 'nothing is disconnected once refusing failed');
});
