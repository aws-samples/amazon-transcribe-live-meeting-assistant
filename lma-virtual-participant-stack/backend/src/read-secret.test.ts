/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/** The live view's signing secret, written for websockify's token check (read-secret.ts). */
import { strict as assert } from 'node:assert';
import { mkdtempSync, readFileSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { writeSecretFile } from './read-secret.js';

const dir = () => mkdtempSync(join(tmpdir(), 'read-secret-'));

test('writes the secret string to a file only the owner can read', async () => {
    const path = join(dir(), 'secret');
    const sent: any[] = [];
    const ok = await writeSecretFile(
        { send: async (command: any) => { sent.push(command.input); return { SecretString: 'k'.repeat(64) }; } },
        'arn:aws-us-gov:secretsmanager:us-gov-west-1:111122223333:secret:vnc',
        path,
    );
    assert.equal(ok, true);
    assert.equal(readFileSync(path, 'utf8'), 'k'.repeat(64));
    assert.equal(statSync(path).mode & 0o777, 0o600);
    assert.deepEqual(sent, [{ SecretId: 'arn:aws-us-gov:secretsmanager:us-gov-west-1:111122223333:secret:vnc' }]);
});

test('leaves the file empty when the secret cannot be read', async () => {
    const path = join(dir(), 'secret');
    const ok = await writeSecretFile(
        { send: async () => { throw new Error('AccessDeniedException'); } },
        'x',
        path,
    );
    assert.equal(ok, false);
    assert.equal(readFileSync(path, 'utf8'), '');
});

test('leaves the file empty for a secret with no string', async () => {
    const path = join(dir(), 'secret');
    assert.equal(await writeSecretFile({ send: async () => ({}) }, 'x', path), false);
    assert.equal(readFileSync(path, 'utf8'), '');
});
