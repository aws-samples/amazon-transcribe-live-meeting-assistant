/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The two writes `entrypoint.sh` makes to this task's own Virtual Participant
 * record before the Node app starts, made with the AWS SDK for JavaScript the
 * Virtual Participant already ships (the image has no AWS CLI):
 *
 *   node dist/vp-record.js booting
 *     Sets status BOOTING, unless the record has already reached a terminal
 *     status (the guard the state machine and the task reaper use).
 *
 *   node dist/vp-record.js vnc-credential < credential
 *     Sets vncPassword to the credential read from standard input, so the value
 *     never appears in the process list or the log.
 *
 * The record is named by VIRTUAL_PARTICIPANT_ID in VP_TABLE_NAME. The exit status
 * is 0 when the write succeeded and 1 otherwise (2 for a usage error); nothing
 * but the outcome is printed.
 */
import { DynamoDBClient, UpdateItemCommand, type UpdateItemCommandInput } from '@aws-sdk/client-dynamodb';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

/**
 * Refuses the BOOTING write once the record has an outcome: the guard the state
 * machine and VPTaskReaperFunction use (test_vp_template.py holds them equal).
 */
export const TERMINAL_STATUS_GUARD =
    'attribute_exists(id) AND NOT (#s IN (:failed, :completed, :ended, :cancelled))';

export interface RecordWriter {
    send(command: UpdateItemCommand): Promise<unknown>;
}

export interface RecordTarget {
    tableName: string;
    vpId: string;
}

/** The conditional BOOTING write: refused (no change) once the record has an outcome. */
export function bootingUpdate(target: RecordTarget, now: Date = new Date()): UpdateItemCommandInput {
    return {
        TableName: target.tableName,
        Key: { id: { S: target.vpId } },
        UpdateExpression: 'SET #s = :s, updatedAt = :u',
        ConditionExpression: TERMINAL_STATUS_GUARD,
        ExpressionAttributeNames: { '#s': 'status' },
        ExpressionAttributeValues: {
            ':s': { S: 'BOOTING' },
            ':u': { S: now.toISOString() },
            ':failed': { S: 'FAILED' },
            ':completed': { S: 'COMPLETED' },
            ':ended': { S: 'ENDED' },
            ':cancelled': { S: 'CANCELLED' },
        },
    };
}

/** The live view's per-boot VNC credential, on this task's own record. */
export function vncCredentialUpdate(target: RecordTarget, credential: string): UpdateItemCommandInput {
    return {
        TableName: target.tableName,
        Key: { id: { S: target.vpId } },
        UpdateExpression: 'SET vncPassword = :p',
        ExpressionAttributeValues: { ':p': { S: credential } },
    };
}

/** Send one update; true when it was applied, false on any failure (a refused condition included). */
export async function applyUpdate(client: RecordWriter, input: UpdateItemCommandInput): Promise<boolean> {
    try {
        await client.send(new UpdateItemCommand(input));
        return true;
    } catch {
        return false;
    }
}

/** Run one command; the exit status the script returns. */
export async function run(
    command: string | undefined,
    env: NodeJS.ProcessEnv,
    readInput: () => string,
    client: RecordWriter,
): Promise<number> {
    const tableName = env.VP_TABLE_NAME ?? '';
    const vpId = env.VIRTUAL_PARTICIPANT_ID ?? '';
    if (command !== 'booting' && command !== 'vnc-credential') {
        console.error('usage: node vp-record.js booting | vnc-credential < credential');
        return 2;
    }
    if (!tableName || !vpId) {
        return 1;
    }
    const target = { tableName, vpId };
    if (command === 'booting') {
        return (await applyUpdate(client, bootingUpdate(target))) ? 0 : 1;
    }
    let credential = '';
    try {
        credential = readInput().trim();
    } catch {
        credential = '';
    }
    if (!credential) {
        return 1;
    }
    return (await applyUpdate(client, vncCredentialUpdate(target, credential))) ? 0 : 1;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
    const client = new DynamoDBClient({});
    run(process.argv[2], process.env, () => readFileSync(0, 'utf8'), client).then((status) => {
        process.exit(status);
    });
}
