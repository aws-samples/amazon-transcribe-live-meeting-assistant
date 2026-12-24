/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * MicroVM ASR engine client for the Virtual Participant: the single-channel
 * counterpart of the transcriber's per-channel sessions. The engine restarts its
 * segment numbering and clock on every connection, so a reconnect bumps a
 * generation counter and carries a cumulative time offset.
 */
import WebSocket from 'ws';
import { LambdaClient, InvokeCommand } from '@aws-sdk/client-lambda';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { createSignedFetcher } from 'aws-sigv4-fetch';
import { meterAsrMicrovm } from './metering.js';
import { createLogger } from './logger.js';
import {
    microvmRowLanguageCode,
    parseBundleLanguages,
    transcribeOnlyOptions,
    type TranscribeOnlyOptionSettings,
} from './configuration-store.js';
import { REMOTE_CHANNEL, type SpeechChannel } from './channels.js';

const log = createLogger('asr-microvm-client');

const AWS_REGION = process.env.AWS_REGION || 'us-east-1';
const ASR_LAUNCHER_FUNCTION_ARN = process.env.ASR_LAUNCHER_FUNCTION_ARN || '';
// Development escape hatch: connect straight to a locally running ASR server.
const ASR_DIRECT_ENDPOINT = process.env.ASR_DIRECT_ENDPOINT || '';
const ASR_PORT = 8080;
export const ASR_SAMPLE_RATE = 16000;
const BYTES_PER_SECOND = ASR_SAMPLE_RATE * 2;
const ASR_READY_TIMEOUT_MS = parseInt(process.env.ASR_READY_TIMEOUT_MS || '30000', 10);
const ASR_FINISH_TIMEOUT_MS = parseInt(process.env.ASR_FINISH_TIMEOUT_MS || '5000', 10);
// How much longer finishing waits for the engine's last finals, per second of the
// connection's audio not yet finalised, and the ceiling on the whole wait.
const ASR_FINISH_MS_PER_OPEN_SECOND = parseInt(process.env.ASR_FINISH_MS_PER_OPEN_SECOND || '2000', 10);
const ASR_FINISH_MAX_WAIT_MS = parseInt(process.env.ASR_FINISH_MAX_WAIT_MS || '60000', 10);
const ASR_HANDSHAKE_TIMEOUT_MS = parseInt(process.env.ASR_HANDSHAKE_TIMEOUT_MS || '15000', 10);
// Audio held while the MicroVM starts or a session reconnects: 60 s of 16 kHz mono PCM.
const ASR_MAX_PENDING_BYTES = parseInt(process.env.ASR_MAX_PENDING_BYTES || String(16000 * 2 * 60), 10);
// Outbound frame: 100 ms. Backlog frame when flushing after a (re)connect: 5 s.
const ASR_SEND_CHUNK_BYTES = parseInt(process.env.ASR_SEND_CHUNK_BYTES || '3200', 10);
const ASR_BACKLOG_FRAME_BYTES = parseInt(process.env.ASR_BACKLOG_FRAME_BYTES || String(16000 * 2 * 5), 10);
const ASR_MAX_RETRIES = parseInt(process.env.ASR_MAX_RETRIES || '5', 10);
const ASR_RETRY_BACKOFF_MS = parseInt(process.env.ASR_RETRY_BACKOFF_MS || '2000', 10);
const ASR_MAX_BACKOFF_MS = parseInt(process.env.ASR_MAX_BACKOFF_MS || '10000', 10);
const ASR_MIN_BACKOFF_MS = parseInt(process.env.ASR_MIN_BACKOFF_MS || '500', 10);
// A session must stay up this long after `ready` before its retry counter is
// forgiven, so an engine that dies right after ready cannot reconnect forever.
const ASR_HEALTHY_SESSION_MS = parseInt(process.env.ASR_HEALTHY_SESSION_MS || '10000', 10);

const isLocalTest = process.env.LOCAL_TEST === 'true';

export type AsrEngineName = 'transcribe' | 'microvm';

/** The Transcription Engine switches that concern a Virtual Participant. */
export interface AsrRuntimeSwitches {
    virtualParticipantEngineMicrovm: boolean;
    diarizeVirtualParticipant: boolean;
}

/**
 * What a VP uses when the switches cannot be read, or a field is absent: Amazon
 * Transcribe, which every deployment has, and voice separation on, the shipped
 * default (AsrEngine.json in the configuration seeder), which works on either
 * engine. A saved `false` is read as such and wins.
 */
export const DEFAULT_SWITCHES: AsrRuntimeSwitches = {
    virtualParticipantEngineMicrovm: false,
    diarizeVirtualParticipant: true,
};

export interface AsrLease {
    endpointUrl: string;
    microvmId?: string;
    authToken?: string;
}

/** One transcript row from the engine, on the meeting timeline (seconds). */
export interface AsrSegment {
    segmentId: string;
    startSec: number;
    endSec: number;
    text: string;
    isPartial: boolean;
    /** Engine voice id (spk_0, spk_1, ...) when diarization is active; otherwise undefined. */
    speaker?: string;
    /**
     * Which engine session produced the row. Voice ids are numbered afresh by
     * every session, including a reconnect, so `spk_0` means the same voice only
     * within one value of this.
     */
    session?: string;
    /**
     * The row's language as a locale (`es-US`), from the language the engine
     * named for a final's text (microvmRowLanguageCode). Absent on partials and
     * when the engine named none.
     */
    languageCode?: string;
}

export type SegmentHandler = (segment: AsrSegment) => void;

interface AsrServerMessage {
    type: string;
    segment?: number;
    text?: string;
    start?: number;
    end?: number;
    speaker?: string | null;
    /** Base language (`es`) of a final's text; absent or null when the engine names none. */
    language?: string | null;
    code?: string;
    message?: string;
    audio_seconds?: number;
    segments?: number;
    effective_config?: { diarize?: boolean; hotwords?: string[] };
}

export const isMicrovmAsrConfigured = (): boolean =>
    ASR_LAUNCHER_FUNCTION_ARN.length > 0 || ASR_DIRECT_ENDPOINT.length > 0;

/**
 * This VP's Amazon Transcribe options, from its environment, which carries the
 * Configuration page's values once stack-settings.ts has applied them. Redaction
 * is the flag as saved (CONTENT_REDACTION_REQUESTED), or the task's combined
 * flag when the saved one is not known. The VP has no custom language model
 * setting, so none is ever named.
 */
export const vpTranscribeOnlySettings = (
    env: Record<string, string | undefined> = process.env,
): TranscribeOnlyOptionSettings => {
    const flag = (name: string): boolean => (env[name] ?? '').trim().toLowerCase() === 'true';
    return {
        languageCode: env.TRANSCRIBE_LANGUAGE_CODE || 'en-US',
        contentRedactionEnabled: flag('CONTENT_REDACTION_REQUESTED') || flag('ENABLE_CONTENT_REDACTION'),
        customVocabularyName: env.CUSTOM_VOCABULARY_NAME || '',
        customLanguageModelName: '',
    };
};

/**
 * Per-VP ASR_ENGINE wins (local testing), then the deployment's runtime setting;
 * an engine the deployment cannot serve falls back to Amazon Transcribe.
 *
 * A VP whose Amazon Transcribe options use one the ASR MicroVM engine does not
 * offer (content redaction, a custom vocabulary or language model, language
 * identification, a language the deployed bundle does not transcribe) stays on Amazon Transcribe, so the
 * option is applied rather than dropped. The bundle's languages are ASR_MODEL_LANGUAGES, the ASR stack's
 * AsrModelLanguages output; without it only English is taken. A per-VP ASR_ENGINE=microvm does not override
 * that: the options are the deployment's, set by an administrator.
 */
export function resolveVpAsrEngine(
    switches: AsrRuntimeSwitches,
    override: string | undefined = process.env.ASR_ENGINE,
    transcribeOptions: TranscribeOnlyOptionSettings = vpTranscribeOnlySettings(),
    bundleLanguages: readonly string[] = parseBundleLanguages(process.env.ASR_MODEL_LANGUAGES),
): AsrEngineName {
    const explicit = (override || '').trim().toLowerCase();
    const requested = explicit || (switches.virtualParticipantEngineMicrovm ? 'microvm' : 'transcribe');
    if (requested !== 'microvm') {
        return 'transcribe';
    }
    // Info for a VP that took the deployment's default; a per-VP ASR_ENGINE
    // override is told louder.
    const report = (message: string): void => {
        if (explicit) {
            log.warn(message);
        } else {
            log.info(message);
        }
    };
    if (!isMicrovmAsrConfigured()) {
        // A switch or per-VP override asked for the MicroVM engine on a
        // deployment without it: the expected fallback.
        report('[ASR] MicroVM ASR requested but this deployment has no ASR launcher configured; using Amazon Transcribe.');
        return 'transcribe';
    }
    const transcribeOnly = transcribeOnlyOptions(transcribeOptions, bundleLanguages);
    if (transcribeOnly.length > 0) {
        report(
            `[ASR] MicroVM ASR requested, but this VP's Amazon Transcribe options use ${transcribeOnly.join(', ')}, ` +
                'which the MicroVM engine does not offer; using Amazon Transcribe.',
        );
        return 'transcribe';
    }
    return 'microvm';
}

const GET_ASR_CONFIG = `
  query GetAsrConfig($AsrConfigId: ID!) {
    getAsrConfig(AsrConfigId: $AsrConfigId) {
      virtualParticipantEngineMicrovm
      diarizeVirtualParticipant
    }
  }
`;

/** Read the switches through AppSync (IAM-signed). Never throws: a failed read means Amazon Transcribe. */
export async function fetchAsrRuntimeSwitches(
    graphqlEndpoint: string = process.env.GRAPHQL_ENDPOINT || '',
    fetchImpl: typeof fetch | undefined = undefined,
): Promise<AsrRuntimeSwitches> {
    if (!graphqlEndpoint) {
        return { ...DEFAULT_SWITCHES };
    }
    try {
        const signedFetch = fetchImpl ?? createSignedFetcher({ service: 'appsync', region: AWS_REGION });
        const response = await signedFetch(graphqlEndpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ query: GET_ASR_CONFIG, variables: { AsrConfigId: 'CustomAsrConfig' } }),
        });
        if (!response.ok) {
            log.warn(`[ASR] getAsrConfig returned HTTP ${response.status}; using defaults`);
            return { ...DEFAULT_SWITCHES };
        }
        const body = (await response.json()) as {
            data?: {
                getAsrConfig?: {
                    virtualParticipantEngineMicrovm?: boolean;
                    diarizeVirtualParticipant?: boolean;
                } | null;
            };
            errors?: unknown[];
        };
        if (body.errors?.length) {
            log.warn(`[ASR] getAsrConfig errors: ${JSON.stringify(body.errors)}; using defaults`);
            return { ...DEFAULT_SWITCHES };
        }
        const record = body.data?.getAsrConfig;
        return {
            virtualParticipantEngineMicrovm: record?.virtualParticipantEngineMicrovm === true,
            diarizeVirtualParticipant:
                typeof record?.diarizeVirtualParticipant === 'boolean'
                    ? record.diarizeVirtualParticipant
                    : DEFAULT_SWITCHES.diarizeVirtualParticipant,
        };
    } catch (error: any) {
        log.warn(`[ASR] could not read the ASR config; using defaults: ${error?.message || error}`);
        return { ...DEFAULT_SWITCHES };
    }
}

// --- speaker labels ---------------------------------------------------------

export { formatSpeakerLabel } from './transcribe-diarization.js';
import { formatSpeakerLabel as labelOf } from './transcribe-diarization.js';

/** Roster name plus the engine's voice id when diarization is on, in the transcriber's label format. */
export const speakerNameFor = (rosterName: string, voiceId: string | null | undefined): string => {
    const label = labelOf(voiceId);
    return label === undefined ? rosterName : `${rosterName} (${label})`;
};

// --- launcher ---------------------------------------------------------------

let lambdaClient: LambdaClient | undefined;
const lambda = (): LambdaClient => {
    if (!lambdaClient) {
        lambdaClient = new LambdaClient({
            region: AWS_REGION,
            ...(isLocalTest ? { credentials: defaultProvider() } : {}),
        });
    }
    return lambdaClient;
};

const invokeLauncher = async (payload: Record<string, unknown>): Promise<Record<string, string> | undefined> => {
    if (!ASR_LAUNCHER_FUNCTION_ARN) {
        return undefined;
    }
    try {
        const response = await lambda().send(
            new InvokeCommand({
                FunctionName: ASR_LAUNCHER_FUNCTION_ARN,
                Payload: Buffer.from(JSON.stringify(payload)),
            }),
        );
        if (response.FunctionError) {
            log.error(
                `[ASR] launcher ${payload.action} failed: ${response.FunctionError} ${
                    response.Payload ? Buffer.from(response.Payload).toString('utf8') : ''
                }`,
            );
            return undefined;
        }
        const body = response.Payload
            ? (JSON.parse(Buffer.from(response.Payload).toString('utf8')) as Record<string, string>)
            : undefined;
        if (!body || String(body.ok) !== 'true') {
            log.error(`[ASR] launcher ${payload.action} refused: ${body ? body.reason : 'no response'}`);
            return undefined;
        }
        return body;
    } catch (error: any) {
        log.error(`[ASR] launcher ${payload.action} error: ${error?.message || error}`);
        return undefined;
    }
};

/**
 * The acquire request for a meeting's capture `session`. Sessions from 2 on (a
 * rejoined VP) name theirs, so the launcher starts a MicroVM of their own
 * instead of handing back the first session's, which it would for the same
 * meeting; the first session's request is unchanged.
 */
export const acquireRequest = (callId: string, session = 1): Record<string, unknown> =>
    Number.isInteger(session) && session > 1 ? { action: 'acquire', callId, session } : { action: 'acquire', callId };

export const acquireLease = async (callId: string, session = 1): Promise<AsrLease | undefined> => {
    if (ASR_DIRECT_ENDPOINT) {
        log.info(`[ASR] using ASR_DIRECT_ENDPOINT ${ASR_DIRECT_ENDPOINT} (no MicroVM launch)`);
        return { endpointUrl: ASR_DIRECT_ENDPOINT };
    }
    const started = Date.now();
    const body = await invokeLauncher(acquireRequest(callId, session));
    if (!body) {
        return undefined;
    }
    log.info(`[ASR] acquired ASR MicroVM ${body.microvmId} in ${((Date.now() - started) / 1000).toFixed(1)}s`);
    if (body.microvmId) {
        const memoryMiB = Number((body as Record<string, unknown>).memoryMiB);
        leases.set(body.microvmId, { callId, acquiredAtMs: started, memoryMiB: memoryMiB > 0 ? memoryMiB : 0 });
    }
    return { endpointUrl: `wss://${body.endpoint}`, microvmId: body.microvmId, authToken: body.authToken };
};

/**
 * When each MicroVM this process launched was asked for, and its size, so that
 * whichever path releases it can meter its lifetime for the meeting cost
 * estimate. Keyed by MicroVM id; an entry is removed on release.
 */
const leases = new Map<string, { callId: string; acquiredAtMs: number; memoryMiB: number }>();

/**
 * The size the ASR image is built at when the launcher does not report one: the
 * `BundleMemory` mapping in lma-asr-microvm-stack/template.yaml gives every
 * bundle 8 GiB.
 */
const DEFAULT_ASR_MICROVM_MEMORY_MIB = 8192;

export const releaseLease = async (microvmId: string): Promise<void> => {
    await invokeLauncher({ action: 'release', microvmId });
    const lease = leases.get(microvmId);
    if (lease) {
        leases.delete(microvmId);
        await meterAsrMicrovm(
            lease.callId,
            (Date.now() - lease.acquiredAtMs) / 1000,
            lease.memoryMiB || DEFAULT_ASR_MICROVM_MEMORY_MIB,
            { size: lease.memoryMiB ? 'reported by the launcher' : 'assumed from the image default' },
        );
    }
};

export const subprotocols = (authToken?: string): string[] =>
    authToken
        ? ['lambda-microvms', `lambda-microvms.authentication.${authToken}`, `lambda-microvms.port.${ASR_PORT}`]
        : [];

const backoffDelay = (attempt: number): number =>
    Math.max(ASR_MIN_BACKOFF_MS, Math.min(attempt * ASR_RETRY_BACKOFF_MS, ASR_MAX_BACKOFF_MS));

/**
 * The engine's ingest queue is bounded (64 frames) and drops rather than grows, so
 * a backlog goes out as a few large frames instead of hundreds of 100 ms ones.
 */
export const coalesceBacklog = (pending: Buffer[], maxFrameBytes: number = ASR_BACKLOG_FRAME_BYTES): Buffer[] => {
    const frames: Buffer[] = [];
    let batch: Buffer[] = [];
    let batchBytes = 0;
    for (const chunk of pending) {
        batch.push(chunk);
        batchBytes += chunk.length;
        if (batchBytes >= maxFrameBytes) {
            frames.push(batch.length === 1 ? batch[0] : Buffer.concat(batch));
            batch = [];
            batchBytes = 0;
        }
    }
    if (batchBytes > 0) {
        frames.push(batch.length === 1 ? batch[0] : Buffer.concat(batch));
    }
    return frames;
};

/**
 * How long finishing a session waits for the engine's termination after eos.
 *
 * On eos the engine decodes what it has not yet reached, then closes the
 * utterance still open and sends its final, which is the only row that
 * utterance gets. That takes longer the more audio is not yet finalised, and on
 * a busy MicroVM it has taken well over five seconds, so a fixed grace cut the
 * final off. The wait is the usual grace plus `perOpenSecondMs` per second not
 * yet finalised, up to `maxMs`; an engine that has caught up answers at once.
 */
export const finishWaitMs = (
    unfinalisedSeconds: number,
    baseMs: number = ASR_FINISH_TIMEOUT_MS,
    perOpenSecondMs: number = ASR_FINISH_MS_PER_OPEN_SECOND,
    maxMs: number = ASR_FINISH_MAX_WAIT_MS,
): number => Math.min(Math.max(baseMs, maxMs), baseMs + Math.max(0, unfinalisedSeconds) * perOpenSecondMs);

// --- session ----------------------------------------------------------------

export interface MicrovmAsrSessionOptions {
    callId: string;
    lease: AsrLease;
    diarize: boolean;
    onSegment: SegmentHandler;
    /** False once the meeting is over, so a closed socket is not reconnected. */
    isMeetingLive: () => boolean;
    /** Transcript channel this session feeds; tags its segment ids and log lines. */
    channel?: SpeechChannel;
    /** Ordinal of this run within the meeting, so a restart cannot reuse earlier segment ids. */
    run?: number;
    /** Meeting time already covered by earlier runs; rows continue from here. */
    timeBaseSeconds?: number;
    /**
     * The meeting's language code, which a row in that language takes as its
     * LanguageCode. Defaults to the VP's Amazon Transcribe language setting, read
     * when each row arrives.
     */
    meetingLanguageCode?: () => string;
    /**
     * Words to bias this session's final text towards (the engine's hotwords),
     * such as "LMA" while listening for spoken consent replies. Empty or absent
     * for an unbiased session, which is every transcription session. An image
     * that cannot use them transcribes the session unbiased.
     */
    hotwords?: readonly string[];
}

/** The VP's single ASR session: a WebSocket to the MicroVM plus message-to-row mapping. */
export class MicrovmAsrSession {
    private ws: WebSocket | null = null;
    private open = false;
    private finished = false;
    private gaveUp = false;
    private pending: Buffer[] = [];
    private pendingBytes = 0;
    private outbound: Buffer[] = [];
    private outboundBytes = 0;
    private droppedBytes = 0;
    private generation = 0;
    private timeOffsetSeconds = 0;
    private observedMaxEnd = 0;
    private attempt = 0;
    private readyAt = 0;
    private readyResolve: ((ready: boolean) => void) | null = null;
    private terminationResolve: (() => void) | null = null;
    private diarizeEffective = false;
    private sentBytes = 0;
    private finishing: Promise<void> | null = null;
    private unsentDroppedBytes = 0;
    /** Engine time, on the current connection's clock, up to which the engine has sent finals. */
    private finalisedThroughSeconds = 0;
    private lease: AsrLease;
    private readonly channel: string;
    private readonly logPrefix: string;

    constructor(private readonly options: MicrovmAsrSessionOptions) {
        this.lease = options.lease;
        this.channel = options.channel ?? REMOTE_CHANNEL;
        this.logPrefix = `[ASR ${this.channel}]`;
        this.timeOffsetSeconds = options.timeBaseSeconds ?? 0;
        this.observedMaxEnd = this.timeOffsetSeconds;
    }

    /** Engine time a row starting at the next pushed byte would carry, on the same timeline as segments. */
    get audioSeconds(): number {
        const queued = (this.outboundBytes + this.pendingBytes) / BYTES_PER_SECOND;
        const sent = this.timeOffsetSeconds + this.sentBytes / BYTES_PER_SECOND;
        return Math.max(this.observedMaxEnd, sent) + this.unsentDroppedBytes / BYTES_PER_SECOND + queued;
    }

    get speakerLabelsActive(): boolean {
        return this.diarizeEffective;
    }

    /** True after ASR_MAX_RETRIES consecutive failed reconnects: the session is dead. */
    get hasGivenUp(): boolean {
        return this.gaveUp;
    }

    get microvmId(): string | undefined {
        return this.lease.microvmId;
    }

    /**
     * The MicroVM to connect to. A session can be created, and pushed audio,
     * before its MicroVM is acquired: it holds that audio (up to
     * ASR_MAX_PENDING_BYTES) and sends it when start() connects.
     */
    updateLease(lease: AsrLease): void {
        this.lease = lease;
    }

    /** Seconds of audio waiting for a connection. */
    get heldSeconds(): number {
        return (this.pendingBytes + this.outboundBytes) / BYTES_PER_SECOND;
    }

    /** Connect and wait for the engine's ready handshake. */
    async start(): Promise<boolean> {
        const ready = new Promise<boolean>((resolve) => {
            this.readyResolve = resolve;
        });
        const timer = setTimeout(() => this.settleReady(false), ASR_READY_TIMEOUT_MS);
        this.connect();
        const result = await ready;
        clearTimeout(timer);
        return result;
    }

    pushPcm(monoPcm: Buffer): void {
        if (this.finished || monoPcm.length === 0) {
            return;
        }
        this.outbound.push(monoPcm);
        this.outboundBytes += monoPcm.length;
        if (this.outboundBytes >= ASR_SEND_CHUNK_BYTES) {
            this.flushOutbound();
        }
    }

    private flushOutbound(): void {
        if (this.outboundBytes === 0) {
            return;
        }
        const frame = this.outbound.length === 1 ? this.outbound[0] : Buffer.concat(this.outbound);
        this.outbound = [];
        this.outboundBytes = 0;
        this.send(frame);
    }

    private send(frame: Buffer): void {
        if (this.open && this.ws?.readyState === WebSocket.OPEN) {
            try {
                this.ws.send(frame);
                this.sentBytes += frame.length;
            } catch (error: any) {
                log.warn(`${this.logPrefix} send failed: ${error?.message || error}`);
            }
            return;
        }
        // Not connected yet (the MicroVM is still starting) or reconnecting: buffer,
        // so the opening seconds of a meeting are not lost while it boots.
        this.pending.push(frame);
        this.pendingBytes += frame.length;
        while (this.pendingBytes > ASR_MAX_PENDING_BYTES && this.pending.length > 1) {
            const oldest = this.pending.shift()!;
            if (this.droppedBytes === 0) {
                log.warn(
                    `${this.logPrefix} more than ${(ASR_MAX_PENDING_BYTES / BYTES_PER_SECOND).toFixed(0)}s of audio is waiting for the engine; dropping the oldest`,
                );
            }
            this.pendingBytes -= oldest.length;
            this.droppedBytes += oldest.length;
            this.unsentDroppedBytes += oldest.length;
        }
    }

    /** Flush the tail utterance, then close. */
    finish(): Promise<void> {
        if (!this.finishing) {
            this.finishing = this.finishOnce();
        }
        return this.finishing;
    }

    private async finishOnce(): Promise<void> {
        this.finished = true;
        this.settleReady(false);
        this.flushOutbound();
        if (this.open && this.ws?.readyState === WebSocket.OPEN) {
            const terminated = new Promise<void>((resolve) => {
                this.terminationResolve = resolve;
            });
            // The engine still has to decode what it has not reached (a backlog
            // sent when the connection opened, say) and close the open utterance;
            // that grows with the audio not yet finalised (finishWaitMs).
            const unfinalised = Math.max(0, this.sentBytes / BYTES_PER_SECOND - this.finalisedThroughSeconds);
            const waitMs = finishWaitMs(unfinalised);
            const startedAt = Date.now();
            try {
                this.ws.send(JSON.stringify({ type: 'eos' }));
                let timer: NodeJS.Timeout | undefined;
                const outcome = await Promise.race([
                    terminated.then(() => 'terminated' as const),
                    new Promise<'timeout'>((resolve) => {
                        timer = setTimeout(() => resolve('timeout'), waitMs);
                    }),
                ]);
                clearTimeout(timer);
                if (outcome === 'timeout') {
                    log.warn(
                        `${this.logPrefix} the engine had not finished ${waitMs} ms after the end of the stream (${unfinalised.toFixed(1)}s of audio not yet finalised); closing without its last rows`,
                    );
                } else {
                    log.info(
                        `${this.logPrefix} engine finished ${Date.now() - startedAt} ms after the end of the stream (${unfinalised.toFixed(1)}s of audio had not been finalised)`,
                    );
                }
            } catch (error: any) {
                log.warn(`${this.logPrefix} eos failed: ${error?.message || error}`);
            }
        }
        this.terminationResolve = null;
        this.close();
        if (this.droppedBytes > 0) {
            log.warn(
                `${this.logPrefix} dropped ${(this.droppedBytes / BYTES_PER_SECOND).toFixed(1)}s of audio while disconnected`,
            );
        }
    }

    close(): void {
        this.open = false;
        const socket = this.ws;
        this.ws = null;
        this.pending = [];
        this.pendingBytes = 0;
        if (socket) {
            try {
                socket.removeAllListeners();
                socket.on('error', () => undefined);
                socket.close();
            } catch {
                // already gone
            }
        }
    }

    private settleReady(ready: boolean): void {
        const resolve = this.readyResolve;
        this.readyResolve = null;
        resolve?.(ready);
    }

    private connect(): void {
        if (this.finished) {
            return;
        }
        let socket: WebSocket;
        try {
            socket = new WebSocket(this.lease.endpointUrl, subprotocols(this.lease.authToken), {
                handshakeTimeout: ASR_HANDSHAKE_TIMEOUT_MS,
            });
        } catch (error: any) {
            log.error(`${this.logPrefix} could not open ${this.lease.endpointUrl}: ${error?.message || error}`);
            this.settleReady(false);
            void this.scheduleReconnect();
            return;
        }
        this.ws = socket;

        socket.on('open', () => {
            this.open = true;
            const config = {
                type: 'config',
                sample_rate: ASR_SAMPLE_RATE,
                encoding: 'pcm_s16le',
                channels: 1,
                interim_results: true,
                word_timestamps: false,
                diarize: this.options.diarize,
                // A voice label on partials too, read from the open row's own
                // latest audio, so a live row can be named by its voice before
                // its final (engines without it send none).
                partial_speakers: this.options.diarize,
                max_speakers: 0,
                // Nothing else: the threshold, utterance floor and turn-cut
                // behaviour are the bundle's operating point baked into the image.
                ...(this.options.hotwords?.length ? { hotwords: [...this.options.hotwords] } : {}),
            };
            this.sentBytes = 0;
            this.timeOffsetSeconds += this.unsentDroppedBytes / BYTES_PER_SECOND;
            this.unsentDroppedBytes = 0;
            this.finalisedThroughSeconds = 0;
            try {
                socket.send(JSON.stringify(config));
                for (const frame of coalesceBacklog(this.pending)) {
                    socket.send(frame);
                    this.sentBytes += frame.length;
                }
            } catch (error: any) {
                log.error(`${this.logPrefix} handshake failed: ${error?.message || error}`);
            }
            this.pending = [];
            this.pendingBytes = 0;
        });

        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) {
                return;
            }
            let message: AsrServerMessage;
            try {
                message = JSON.parse(data.toString()) as AsrServerMessage;
            } catch (error: any) {
                log.warn(`${this.logPrefix} unparseable frame: ${error?.message || error}`);
                return;
            }
            this.onMessage(message);
        });

        socket.on('error', (error: Error) => {
            log.error(`${this.logPrefix} websocket error: ${error.message}`);
        });

        socket.on('close', (code: number, reason: Buffer) => {
            this.open = false;
            if (this.finished) {
                // Nothing more can arrive: a finish waiting for termination stops waiting.
                this.terminationResolve?.();
                this.terminationResolve = null;
                return;
            }
            if (!this.options.isMeetingLive()) {
                return;
            }
            log.warn(`${this.logPrefix} session closed unexpectedly (${code} ${reason?.toString() || ''}); reconnecting`);
            this.settleReady(false);
            void this.scheduleReconnect();
        });
    }

    private async scheduleReconnect(): Promise<void> {
        if (this.finished || !this.options.isMeetingLive()) {
            return;
        }
        if (this.readyAt && Date.now() - this.readyAt >= ASR_HEALTHY_SESSION_MS) {
            this.attempt = 0;
        }
        this.readyAt = 0;
        this.attempt += 1;
        if (this.attempt > ASR_MAX_RETRIES) {
            log.error(
                `${this.logPrefix} giving up after ${ASR_MAX_RETRIES} consecutive failures; the rest of this meeting will not be transcribed by the MicroVM engine`,
            );
            this.gaveUp = true;
            return;
        }
        await new Promise((resolve) => setTimeout(resolve, backoffDelay(this.attempt)));
        if (this.finished || !this.options.isMeetingLive()) {
            return;
        }

        // Segment numbering and the engine clock restart on a new connection.
        this.generation += 1;
        this.timeOffsetSeconds = Math.max(
            this.observedMaxEnd,
            this.timeOffsetSeconds + this.sentBytes / BYTES_PER_SECOND,
        );
        this.sentBytes = 0;

        // Mint a fresh token: a long meeting outlives the one that opened the first connection.
        if (this.lease.microvmId) {
            const body = await invokeLauncher({ action: 'token', microvmId: this.lease.microvmId });
            if (body) {
                this.lease = { ...this.lease, authToken: body.authToken };
            }
        }
        if (this.finished || !this.options.isMeetingLive()) {
            return;
        }
        this.connect();
    }

    private onMessage(message: AsrServerMessage): void {
        switch (message.type) {
            case 'ready':
                // The retry counter is forgiven in scheduleReconnect only once the session
                // has stayed up for ASR_HEALTHY_SESSION_MS, not here.
                this.readyAt = Date.now();
                this.diarizeEffective = message.effective_config?.diarize === true;
                if (this.options.diarize && !this.diarizeEffective) {
                    log.warn(
                        '[ASR] per-voice labels were requested but this ASR image has no speaker model baked in; rows carry the roster name only',
                    );
                }
                if (this.options.hotwords?.length && !message.effective_config?.hotwords?.length) {
                    log.info(`${this.logPrefix} this ASR image does not bias towards hotwords; the session is unbiased`);
                }
                log.info(
                    `${this.logPrefix} session ready (generation ${this.generation}, diarize=${this.diarizeEffective}, ` +
                        `hotwords=${message.effective_config?.hotwords?.length ?? 0}, timeOffset=${this.timeOffsetSeconds.toFixed(2)}s)`,
                );
                this.settleReady(true);
                break;
            case 'final':
                this.finalisedThroughSeconds = Math.max(this.finalisedThroughSeconds, message.end ?? message.start ?? 0);
                this.emitSegment(message);
                break;
            case 'partial':
                this.emitSegment(message);
                break;
            case 'termination':
                log.info(
                    `${this.logPrefix} terminated after ${message.audio_seconds?.toFixed(1) ?? '?'}s audio, ${message.segments ?? 0} segment(s)`,
                );
                this.terminationResolve?.();
                this.terminationResolve = null;
                break;
            case 'error':
                log.error(`${this.logPrefix} engine error ${message.code}: ${message.message}`);
                this.settleReady(false);
                break;
            default:
                break;
        }
    }

    private emitSegment(message: AsrServerMessage): void {
        const text = (message.text || '').trim();
        if (text.length === 0) {
            return;
        }
        const startSec = (message.start ?? 0) + this.timeOffsetSeconds;
        const endSec = (message.end ?? message.start ?? 0) + this.timeOffsetSeconds;
        if (endSec > this.observedMaxEnd) {
            this.observedMaxEnd = endSec;
        }
        const languageCode = microvmRowLanguageCode(
            message.type === 'final' ? message.language : undefined,
            this.options.meetingLanguageCode?.() ?? vpTranscribeOnlySettings().languageCode,
        );
        // The id excludes the speaker: a partial's provisional label can be corrected
        // by its final, and both must land on one row.
        this.options.onSegment({
            segmentId: `vp-${this.channel.toLowerCase()}-r${this.options.run ?? 0}-g${this.generation}-s${message.segment ?? 0}`,
            startSec,
            endSec,
            text,
            isPartial: message.type !== 'final',
            speaker: message.speaker ?? undefined,
            session: `r${this.options.run ?? 0}-g${this.generation}`,
            ...(languageCode ? { languageCode } : {}),
        });
    }
}
