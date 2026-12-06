/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The file name a meeting's stored files are named with, and the row that
 * holds it for one meeting.
 *
 * A meeting's files in S3 (its transcript and summary documents, and its key
 * frame, attachment, consent evidence and archive folders) are named from its
 * CallId by the rule below: every character other than an ASCII letter (A-Z,
 * a-z), a digit (0-9), `_` or `.` becomes `_`, and leading and trailing `_`
 * are dropped. Two CallIds can have the same file name, so each file name is
 * held by one meeting in the meeting table, under `PK = SK = sn#<file name>`
 * with the meeting's CallId:
 *
 *  - createCall records it for every new meeting, whatever the meeting source,
 *    and leaves a row that names another meeting as it is;
 *  - a START that creates a meeting claims it here first, and is refused when
 *    the row names another meeting (calleventdata/meeting-session.ts);
 *  - deleting a meeting removes the row when it names that meeting.
 *
 * The rule is posixifyFilename (utils/common.ts), which counts characters as
 * Unicode code points, as Python's `re` and AppSync's templates do, so a CallId
 * has the same file name here, in the Lambda functions that read and delete the
 * files, and in createCall.
 */
import { ConditionalCheckFailedException, DynamoDBClient, PutItemCommand } from '@aws-sdk/client-dynamodb';
import type { AttributeValue } from '@aws-sdk/client-dynamodb';

import { expirationDays } from '../metering';
import { posixifyFilename } from '../utils/common';

/** The partition (and sort key) prefix of the row that holds a file name. */
export const STORAGE_NAME_PREFIX = 'sn#';

/** The meeting table, which the metering records are written to as well. */
export const STORAGE_NAME_TABLE_ENV_VAR = 'METERING_TABLE_NAME';

/** The file name of a meeting's stored files, from its CallId. */
export const meetingStorageName = (callId: string): string => posixifyFilename(callId);

/** The key of the row that holds the file name of `callId`. */
export const storageNameKey = (callId: string): { PK: string; SK: string } => {
    const key = `${STORAGE_NAME_PREFIX}${meetingStorageName(callId)}`;
    return { PK: key, SK: key };
};

/** Whether the file name is now this meeting's, or another meeting holds it. */
export type StorageNameClaim = 'claimed' | 'taken';

/** Writes the row; resolves false when the condition failed. */
export type ConditionalPut = (input: {
    key: { PK: string; SK: string };
    callId: string;
}) => Promise<boolean>;

/**
 * Claim the file name of `callId` for that meeting: the row is written when
 * there is none, or when it already names the same CallId. Throws when the row
 * could not be written for any other reason.
 */
export const claimStorageName = async (callId: string, put: ConditionalPut): Promise<StorageNameClaim> =>
    (await put({ key: storageNameKey(callId), callId })) ? 'claimed' : 'taken';

/**
 * The row a START claims. It expires when a meeting record created now would:
 * after the Retention section's Days to keep meeting records, as read at this
 * meeting's start, or the stack parameter (metering.ts expirationDays). So a
 * claim whose meeting is never created (the START event is lost, say) does not
 * hold the name longer than the meeting would have; createCall keeps this
 * expiry, so the row expires about when the meeting record does (the record's
 * own expiry is worked out when it is created, and differs when this read
 * fell back to the stack parameter). No expiry when the retention is not a
 * positive number of days.
 */
export const storageNameItem = (
    key: { PK: string; SK: string },
    callId: string,
    nowMs: number = Date.now(),
    retention: number | undefined = expirationDays()
): Record<string, AttributeValue> => {
    const item: Record<string, AttributeValue> = { PK: { S: key.PK }, SK: { S: key.SK }, CallId: { S: callId } };
    if (retention !== undefined && Number.isFinite(retention) && retention > 0) {
        item['ExpiresAfter'] = { N: String(Math.floor(nowMs / 1000 + retention * 86400)) };
    }
    return item;
};

let client: DynamoDBClient | undefined;

/**
 * The conditional put against the meeting table, or undefined when the task is
 * given no table (a transcriber deployed without the AI stack's table), in
 * which case no file name is claimed.
 */
export const dynamoDbConditionalPut = (
    table: string | undefined = process.env[STORAGE_NAME_TABLE_ENV_VAR]
): ConditionalPut | undefined => {
    if (!table) {
        return undefined;
    }
    return async ({ key, callId }) => {
        if (!client) {
            client = new DynamoDBClient({ region: process.env['AWS_REGION'] || 'us-east-1' });
        }
        try {
            await client.send(
                new PutItemCommand({
                    TableName: table,
                    Item: storageNameItem(key, callId),
                    ConditionExpression: 'attribute_not_exists(PK) OR CallId = :callId',
                    ExpressionAttributeValues: { ':callId': { S: callId } },
                })
            );
            return true;
        } catch (error) {
            if (
                error instanceof ConditionalCheckFailedException ||
                (error as { name?: string } | null)?.name === 'ConditionalCheckFailedException'
            ) {
                return false;
            }
            throw error;
        }
    };
};
