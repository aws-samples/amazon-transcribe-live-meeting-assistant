/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting's queue of browser commands, read from RealtimeTable.
 *
 * The meeting assistant's control_vp_browser tool queues a command for the
 * meeting's Virtual Participant (lma_realtime/vp_commands.py): an item under
 * `vpcmd#<callIdHash>` whose sort key is a sequence number, with the command as
 * JSON text in `Command` and the time it was queued in `CreatedAt`. While the
 * MCP command handler runs, this reads the queue every half second, hands each
 * command to the handler once, in order, and deletes it. A command older than
 * STALE_SECONDS when it is first seen is deleted without being run: it was
 * queued for a page the person asking has stopped looking at.
 *
 * Every read is of the whole (short) queue rather than after a cursor: two
 * writers' clocks may differ, so a command can arrive with a sequence number
 * lower than one already read. Commands already handled are remembered by
 * sequence number, so an item still returned by an eventually consistent read
 * after its deletion is not run twice.
 */
import { createHash } from 'crypto';
import { DeleteItemCommand, DynamoDBClient, QueryCommand } from '@aws-sdk/client-dynamodb';
import { createLogger } from './logger.js';

const log = createLogger('vp-command-queue');

export const POLL_INTERVAL_MS = 500;
export const STALE_SECONDS = 60;
/** How many handled sequence numbers are remembered. */
export const SEEN_LIMIT = 500;
/**
 * The browser tools a queued command may name: the two the meeting assistant
 * offers (lma_realtime/vp_commands.py TOOL_NAMES, which the producer checks).
 * The queue's reader holds the same list, so nothing else reaches the browser.
 */
export const TOOL_NAMES: ReadonlySet<string> = new Set(['new_page', 'take_screenshot']);

/** A command as the meeting assistant queues it. */
export interface VpCommand {
    commandId: string;
    toolName: string;
    /** The tool's arguments, as JSON text (or already parsed). */
    arguments?: string | Record<string, unknown>;
    CallId?: string;
    [key: string]: unknown;
}

/** One queued item, as the store returns it. */
export interface QueuedItem {
    seq: string;
    createdAt: number | undefined;
    command: string | undefined;
}

/** Where the queue is kept: RealtimeTable, or a fake in tests. */
export interface CommandStore {
    pending(partition: string): Promise<QueuedItem[]>;
    remove(partition: string, seq: string): Promise<void>;
}

/** The queue's name for a meeting: 16 hex characters of SHA-256(CallId). */
export const callIdHash = (callId: string): string =>
    createHash('sha256').update(callId, 'utf8').digest('hex').substring(0, 16);

export const queuePartition = (callId: string): string => `vpcmd#${callIdHash(callId)}`;

/** The queue in RealtimeTable (REALTIME_TABLE). */
export class DynamoCommandStore implements CommandStore {
    constructor(
        private readonly table: string,
        private readonly client: Pick<DynamoDBClient, 'send'> = new DynamoDBClient({}),
    ) {}

    async pending(partition: string): Promise<QueuedItem[]> {
        const items: QueuedItem[] = [];
        let start: Record<string, any> | undefined;
        do {
            const page: any = await this.client.send(
                new QueryCommand({
                    TableName: this.table,
                    KeyConditionExpression: 'PK = :pk',
                    ExpressionAttributeValues: { ':pk': { S: partition } },
                    ProjectionExpression: 'SK, CreatedAt, #c',
                    ExpressionAttributeNames: { '#c': 'Command' },
                    ExclusiveStartKey: start,
                }),
            );
            for (const raw of page.Items ?? []) {
                const seq = raw.SK?.S;
                if (!seq) continue;
                const created = raw.CreatedAt?.N !== undefined ? Number(raw.CreatedAt.N) : undefined;
                items.push({ seq, createdAt: Number.isFinite(created) ? created : undefined, command: raw.Command?.S });
            }
            start = page.LastEvaluatedKey;
        } while (start);
        return items;
    }

    async remove(partition: string, seq: string): Promise<void> {
        await this.client.send(
            new DeleteItemCommand({ TableName: this.table, Key: { PK: { S: partition }, SK: { S: seq } } }),
        );
    }
}

export interface VpCommandQueueOptions {
    callId: string;
    store: CommandStore;
    handle: (command: VpCommand) => Promise<void>;
    intervalMs?: number;
    staleSeconds?: number;
    /** Epoch milliseconds; injected in tests. */
    now?: () => number;
}

/** Reads one meeting's queue and runs each command once. */
export class VpCommandQueue {
    private readonly partition: string;
    private readonly intervalMs: number;
    private readonly staleSeconds: number;
    private readonly now: () => number;
    private readonly seen: string[] = [];
    private readonly seenSet = new Set<string>();
    private timer: NodeJS.Timeout | null = null;
    private running = false;
    private lastFailureLog = 0;

    constructor(private readonly options: VpCommandQueueOptions) {
        this.partition = queuePartition(options.callId);
        this.intervalMs = options.intervalMs ?? POLL_INTERVAL_MS;
        this.staleSeconds = options.staleSeconds ?? STALE_SECONDS;
        this.now = options.now ?? Date.now;
    }

    get name(): string {
        return this.partition;
    }

    start(): void {
        if (this.running) return;
        this.running = true;
        this.schedule(0);
    }

    stop(): void {
        this.running = false;
        if (this.timer) {
            clearTimeout(this.timer);
            this.timer = null;
        }
    }

    isRunning(): boolean {
        return this.running;
    }

    private schedule(delay: number): void {
        if (!this.running) return;
        this.timer = setTimeout(async () => {
            this.timer = null;
            await this.pollOnce();
            this.schedule(this.intervalMs);
        }, delay);
        this.timer.unref?.();
    }

    private remember(seq: string): void {
        this.seenSet.add(seq);
        this.seen.push(seq);
        while (this.seen.length > SEEN_LIMIT) {
            this.seenSet.delete(this.seen.shift() as string);
        }
    }

    private async drop(seq: string): Promise<void> {
        try {
            await this.options.store.remove(this.partition, seq);
        } catch (error) {
            // Left to its ten-minute expiry; it is remembered, so not run again.
            log.warn(`Could not delete queued command ${seq}:`, error);
        }
    }

    /** One read of the queue; resolves to the number of commands run. Never throws. */
    async pollOnce(): Promise<number> {
        let items: QueuedItem[];
        try {
            items = await this.options.store.pending(this.partition);
        } catch (error) {
            if (this.now() - this.lastFailureLog > 60_000) {
                this.lastFailureLog = this.now();
                log.warn('Reading the browser command queue failed:', error);
            }
            return 0;
        }
        items.sort((a, b) => (a.seq < b.seq ? -1 : a.seq > b.seq ? 1 : 0));
        let ran = 0;
        for (const item of items) {
            if (this.seenSet.has(item.seq)) continue;
            this.remember(item.seq);
            const ageSeconds = item.createdAt === undefined ? 0 : this.now() / 1000 - item.createdAt;
            let command: VpCommand | undefined;
            try {
                command = item.command ? (JSON.parse(item.command) as VpCommand) : undefined;
            } catch {
                command = undefined;
            }
            if (!command || typeof command.toolName !== 'string') {
                log.warn(`Dropping queued item ${item.seq}: not a command`);
            } else if (!TOOL_NAMES.has(command.toolName)) {
                log.warn(`Dropping queued item ${item.seq}: ${JSON.stringify(command.toolName).slice(0, 80)} is not a browser tool the assistant may use`);
            } else if (ageSeconds > this.staleSeconds) {
                log.info(`Dropping command ${command.commandId} (${command.toolName}): queued ${Math.round(ageSeconds)} s ago`);
            } else {
                try {
                    await this.options.handle(command);
                    ran += 1;
                } catch (error) {
                    log.error(`Command ${command.commandId} (${command.toolName}) failed:`, error);
                }
            }
            await this.drop(item.seq);
        }
        return ran;
    }
}
