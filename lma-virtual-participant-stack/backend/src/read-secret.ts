/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Write a Secrets Manager secret's string to a file only this user can read.
 *
 * `entrypoint.sh` runs it (`node dist/read-secret.js <secret-arn> <file>`)
 * before websockify starts, for the live view's token check in the task
 * (vnc/lma_vnc_token.py): the image has the AWS SDK for JavaScript, which the
 * Virtual Participant uses, but no AWS CLI. The file is created with mode 0600
 * and is left empty when the secret cannot be read, so the token check then
 * refuses every viewer. Nothing is logged but the outcome: the value never
 * reaches the output.
 */
import { GetSecretValueCommand, SecretsManagerClient } from '@aws-sdk/client-secrets-manager';
import { writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export interface SecretReader {
    send(command: GetSecretValueCommand): Promise<{ SecretString?: string }>;
}

/** Write the secret's string to `path` (mode 0600); false, with the file empty, on any failure. */
export async function writeSecretFile(
    client: SecretReader,
    secretId: string,
    path: string,
): Promise<boolean> {
    let value = '';
    try {
        const response = await client.send(new GetSecretValueCommand({ SecretId: secretId }));
        value = response.SecretString ?? '';
    } catch {
        value = '';
    }
    writeFileSync(path, value, { mode: 0o600 });
    return value !== '';
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
    const [secretId, path] = process.argv.slice(2);
    if (!secretId || !path) {
        console.error('usage: node read-secret.js <secret-arn> <file>');
        process.exit(2);
    }
    writeSecretFile(new SecretsManagerClient({}), secretId, path).then((ok) => {
        process.exit(ok ? 0 : 1);
    });
}
