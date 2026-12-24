/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Listening for spoken consent replies while the meeting consent flow withholds
 * capture (docs/meeting-consent.md, "Spoken replies").
 *
 * While consent is awaited nothing is captured: no transcript, no recording, no
 * voice assistant. To hear a reply said aloud, the meeting audio still has to
 * reach a speech engine, so this streams it, on a session of its own, to the
 * meeting's transcription engine (Amazon Transcribe or the on-demand MicroVM
 * engine, chosen as transcription chooses it), and hands each final result to
 * the consent flow (spoken-replies.ts) with the name of the participant the
 * platform showed speaking. Nothing else is done with what it hears:
 *
 * - It is a separate session from the transcription service's, with its own
 *   capture of the meeting audio (meeting_audio.monitor, which never carries the
 *   voice assistant's voice). Nothing it hears is written to Kinesis, the
 *   transcript or the recording, and its text is not kept once the consent
 *   flow has read it. Nothing here logs its text; at the DEBUG log level only,
 *   the consent flow logs the text of a result that is close to a reply but
 *   was not read as one (MeetingConsentFlow.handleSpeech).
 * - Partial results are never read.
 * - What it logs about a session is numbers only (ListeningStats): seconds of
 *   audio sent, how many final results came back and when the last one did,
 *   and the audio level sent, so a spoken reply that was never acted on
 *   leaves a trace that tells silent audio from an engine that finalises
 *   nothing, without logging what was said.
 * - When consent is granted the session is closed, and transcription starts on
 *   sessions of its own, so no audio heard while consent was awaited reaches
 *   the transcript.
 *
 * The engines are injected (scribe.ts supplies the real ones), so the tests can
 * drive it with fakes.
 */
import type { AsrEngineName } from './asr-microvm-client.js';
import { onParticipantSeen } from './consent-roster.js';
import { RosterTimeline } from './roster-timeline.js';
import { noteSpokenUtterance, SpokenUtterance } from './spoken-replies.js';
import { createLogger } from './logger.js';

const log = createLogger('consent-listener');

/** Mono 16 kHz PCM16, the format both engines are sent. */
const BYTES_PER_SECOND = 16000 * 2;
const SAMPLES_PER_SECOND = 16000;

/**
 * The words a MicroVM engine session listening for spoken replies is biased
 * towards (its hotwords): the addressee every spoken reply starts with. Only
 * that session is biased; the meeting's transcription never is. Measured for
 * issue #1096 on synthetic speech with the default bundle, this took "LMA" from
 * 35 (greedy decoding, as before) to 40 of 40 clips found at 10 dB SNR with no false "LMA" in ordinary
 * sentences; the engine sets the bias strength.
 */
export const CONSENT_LISTENING_HOTWORDS: readonly string[] = ['LMA'];

/** A second of audio whose level is below this is counted as silent. */
export const SILENT_SECOND_DBFS = -60;

/** The level of `sumSquares` over `samples` PCM16 samples, in dBFS (-Infinity for digital silence). */
const dbfs = (sumSquares: number, samples: number): number =>
    samples > 0 ? 10 * Math.log10(sumSquares / samples / (32768 * 32768)) : -Infinity;

const formatDb = (value: number): string => (Number.isFinite(value) ? `${value.toFixed(1)} dBFS` : 'digital silence');

/**
 * Numbers about one listening session, for its log lines: never its text.
 * The audio clock is the session's own (seconds of audio sent to it), the
 * clock its final results are timed on.
 */
export class ListeningStats {
    private bytes = 0;

    private sumSquares = 0;

    private samples = 0;

    private secondSquares = 0;

    private secondSamples = 0;

    private loudestSecond = -Infinity;

    private seconds = 0;

    private silentSeconds = 0;

    private carry: number | null = null;

    private finals = 0;

    private lastFinalEnd: number | null = null;

    /** Seconds of audio sent so far. */
    get audioSeconds(): number {
        return this.bytes / BYTES_PER_SECOND;
    }

    /** How many final results the session has returned. */
    get finalResults(): number {
        return this.finals;
    }

    notePcm(pcm: Buffer): void {
        this.bytes += pcm.length;
        let offset = 0;
        // A chunk can end in the middle of a sample; its first byte waits for the next chunk.
        if (this.carry !== null && pcm.length > 0) {
            this.addSample(Buffer.from([this.carry, pcm[0]]).readInt16LE(0));
            this.carry = null;
            offset = 1;
        }
        for (; offset + 1 < pcm.length; offset += 2) {
            this.addSample(pcm.readInt16LE(offset));
        }
        if (offset < pcm.length) this.carry = pcm[offset];
    }

    /** A final result with text, ending at `endSec` on the session's audio clock. */
    noteFinal(endSec: number): void {
        this.finals += 1;
        if (Number.isFinite(endSec)) {
            this.lastFinalEnd = Math.max(this.lastFinalEnd ?? 0, endSec);
        }
    }

    /** One line: audio sent, final results and the last one's time, and the level sent. */
    summary(): string {
        const sent = this.audioSeconds;
        const last =
            this.finals === 0
                ? 'none'
                : this.lastFinalEnd === null
                  ? 'untimed'
                  : `last ending at ${this.lastFinalEnd.toFixed(1)}s, ${Math.max(0, sent - this.lastFinalEnd).toFixed(1)}s before now`;
        const level =
            this.samples === 0
                ? 'no audio'
                : `mean ${formatDb(dbfs(this.sumSquares, this.samples))}, loudest second ${formatDb(this.loudestSecond)}, ` +
                  `${this.silentSeconds} of ${this.seconds} whole second(s) below ${SILENT_SECOND_DBFS} dBFS`;
        return `${sent.toFixed(1)}s of audio sent; ${this.finals} final result(s) (${last}); level ${level}`;
    }

    private addSample(sample: number): void {
        const square = sample * sample;
        this.sumSquares += square;
        this.samples += 1;
        this.secondSquares += square;
        this.secondSamples += 1;
        if (this.secondSamples === SAMPLES_PER_SECOND) {
            const level = dbfs(this.secondSquares, this.secondSamples);
            this.seconds += 1;
            if (level < SILENT_SECOND_DBFS) this.silentSeconds += 1;
            if (level > this.loudestSecond) this.loudestSecond = level;
            this.secondSquares = 0;
            this.secondSamples = 0;
        }
    }
}

/** One final result, timed on the session's own audio clock (seconds of audio sent to it). */
export interface HeardResult {
    text: string;
    startSec: number;
    endSec: number;
}

/** One open engine session. */
export interface ListeningSession {
    /** Sends mono 16 kHz PCM16 of the meeting audio. */
    push(pcm: Buffer): void;
    /** Ends the session; resolves once it has stopped and will report nothing more. */
    close(): Promise<void>;
}

export interface ListenerEngines {
    /** The engine this meeting is transcribed with, chosen as transcription chooses it. */
    resolveEngine(): Promise<AsrEngineName>;
    /**
     * Opens an Amazon Transcribe session. `onFinal` gets each final result;
     * `onEnded` is called once if the session ends on its own (closed by the
     * service, or failed). Null when it could not be opened.
     */
    openTranscribe(onFinal: (result: HeardResult) => void, onEnded: () => void): Promise<ListeningSession | null>;
    /** Opens a MicroVM engine session; null when none is available, and Amazon Transcribe is used. */
    openMicrovm(onFinal: (result: HeardResult) => void, onEnded: () => void): Promise<ListeningSession | null>;
    /** Starts capturing the meeting audio; answers a function that stops it. */
    captureMeetingAudio(onPcm: (pcm: Buffer) => void): () => void;
}

export interface ConsentListenerOptions {
    engines: ListenerEngines;
    /** The VP's own names, never attributed a reply. */
    ownIdentities: string[];
    /** How late the platform reports a change of active speaker (scribe.ts rosterLagSeconds). */
    lagSeconds: () => number;
    /** The participant shown speaking when listening starts, or "none". */
    currentSpeaker?: () => string;
    /** Where heard utterances go; the consent flow's registry by default. */
    onHeard?: (utterance: SpokenUtterance) => void;
    /** Wait before reopening a session that ended on its own. */
    retryMs?: number;
    /** Sessions that end within this long of opening count as failures. */
    healthySessionMs?: number;
    /** Consecutive failures after which listening stops until it is asked for again. */
    maxFailures?: number;
    clock?: () => number;
    sleep?: (ms: number) => Promise<void>;
    /** Seconds of audio between a session's progress lines (ListeningStats); 0 for none. */
    reportEverySeconds?: number;
    /** Where the session's progress and closing lines go; the logger by default. */
    report?: (line: string) => void;
}

export class ConsentListener {
    private readonly options: ConsentListenerOptions;

    private readonly onHeard: (utterance: SpokenUtterance) => void;

    private readonly clock: () => number;

    private readonly sleep: (ms: number) => Promise<void>;

    private wanted = false;

    private session: ListeningSession | null = null;

    private stopCapture: (() => void) | null = null;

    /** Ends the wait for the open session, when it is closed from here. */
    private endWait: (() => void) | null = null;

    private stopSightings: (() => void) | null = null;

    private timeline: RosterTimeline | null = null;

    private bytesSent = 0;

    private stats: ListeningStats | null = null;

    private nextReportSeconds = 0;

    private readonly report: (line: string) => void;

    /** Bumped on every start and stop, so a session opened for an older request is closed. */
    private generation = 0;

    private running: Promise<void> = Promise.resolve();

    /** The engine the current session runs on, for tests and logs. */
    engine: AsrEngineName | null = null;

    constructor(options: ConsentListenerOptions) {
        this.options = options;
        this.onHeard = options.onHeard ?? noteSpokenUtterance;
        this.clock = options.clock ?? Date.now;
        this.sleep = options.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
        this.report = options.report ?? ((line) => log.info(line));
    }

    /** Whether listening has been asked for and not stopped. */
    get listening(): boolean {
        return this.wanted;
    }

    /** Starts listening, if it is not already. */
    start(): void {
        if (this.wanted) return;
        this.wanted = true;
        this.generation += 1;
        const generation = this.generation;
        // Who is speaking, on this session's own audio clock.
        this.stopSightings = onParticipantSeen((name) => this.timeline?.record(this.clockSeconds(), name));
        const previous = this.running;
        this.running = previous.then(() => this.run(generation));
    }

    /** Stops listening; resolves once the session is closed and will report nothing more. */
    async stop(): Promise<void> {
        if (this.wanted) {
            this.wanted = false;
            this.generation += 1;
            this.stopSightings?.();
            this.stopSightings = null;
            await this.closeSession();
        }
        await this.running;
    }

    private clockSeconds(): number {
        return this.bytesSent / BYTES_PER_SECOND;
    }

    private current(generation: number): boolean {
        return this.wanted && this.generation === generation;
    }

    private async run(generation: number): Promise<void> {
        let failures = 0;
        const maxFailures = this.options.maxFailures ?? 5;
        while (this.current(generation)) {
            const openedAt = this.clock();
            const ended = await this.openOnce(generation);
            if (!this.current(generation)) return;
            if (ended === 'not-opened' || this.clock() - openedAt < (this.options.healthySessionMs ?? 10_000)) {
                failures += 1;
            } else {
                failures = 0;
            }
            if (failures >= maxFailures) {
                log.error(`[consent] stopped listening for spoken replies after ${failures} failed sessions; chat replies are still read`);
                this.wanted = false;
                this.stopSightings?.();
                this.stopSightings = null;
                return;
            }
            await this.sleep(this.options.retryMs ?? 5000);
        }
    }

    /** Opens one session and waits for it to end; answers why it ended. */
    private async openOnce(generation: number): Promise<'ended' | 'not-opened'> {
        let resolveEnded: () => void = () => undefined;
        const endedOnItsOwn = new Promise<void>((resolve) => {
            resolveEnded = resolve;
        });
        let session: ListeningSession | null = null;
        const onFinal = (result: HeardResult): void => {
            // Only the session that is open now, and only while listening is wanted.
            if (!this.current(generation) || this.session !== session) return;
            this.heard(result);
        };
        const onEnded = (): void => resolveEnded();
        this.endWait = resolveEnded;
        try {
            const engine = await this.options.engines.resolveEngine();
            if (!this.current(generation)) return 'ended';
            if (engine === 'microvm') {
                session = await this.options.engines.openMicrovm(onFinal, onEnded);
                if (session) this.engine = 'microvm';
                else log.warn('[consent] no MicroVM engine session for spoken replies; listening with Amazon Transcribe');
            }
            if (!session && this.current(generation)) {
                session = await this.options.engines.openTranscribe(onFinal, onEnded);
                if (session) this.engine = 'transcribe';
            }
        } catch (error) {
            log.warn(`[consent] could not open a session to listen for spoken replies: ${String(error)}`);
            session = null;
        }
        if (!session) return 'not-opened';
        if (!this.current(generation)) {
            await session.close().catch(() => undefined);
            return 'ended';
        }
        this.session = session;
        this.bytesSent = 0;
        const stats = new ListeningStats();
        this.stats = stats;
        const every = this.options.reportEverySeconds ?? 60;
        this.nextReportSeconds = every;
        this.timeline = new RosterTimeline(this.options.ownIdentities);
        const speaking = this.options.currentSpeaker?.();
        if (speaking) this.timeline.record(0, speaking);
        const open = session;
        this.stopCapture = this.options.engines.captureMeetingAudio((pcm) => {
            if (this.session !== open) return;
            this.bytesSent += pcm.length;
            stats.notePcm(pcm);
            if (every > 0 && stats.audioSeconds >= this.nextReportSeconds) {
                // The next whole interval after now, so a chunk that crosses
                // more than one boundary still gives one line.
                this.nextReportSeconds = (Math.floor(stats.audioSeconds / every) + 1) * every;
                this.report(`[consent] listening for spoken replies: ${stats.summary()}`);
            }
            open.push(pcm);
        });
        log.info(`[consent] listening for spoken replies (${this.engine === 'microvm' ? 'MicroVM engine' : 'Amazon Transcribe'})`);
        await endedOnItsOwn;
        if (this.session === open) {
            log.info('[consent] the session listening for spoken replies ended; reopening it');
            await this.closeSession();
        }
        return 'ended';
    }

    /** Closes the open session, if any. Its capture stops first, so nothing more is sent to it. */
    private async closeSession(): Promise<void> {
        const session = this.session;
        this.session = null;
        this.endWait?.();
        this.endWait = null;
        this.stopCapture?.();
        this.stopCapture = null;
        this.timeline = null;
        const stats = this.stats;
        this.stats = null;
        if (session && stats) {
            this.report(`[consent] the session listening for spoken replies closed: ${stats.summary()}`);
        }
        if (session) {
            try {
                await session.close();
            } catch (error) {
                log.warn(`[consent] could not close the session listening for spoken replies: ${String(error)}`);
            }
            log.info('[consent] stopped listening for spoken replies');
        }
    }

    private heard(result: HeardResult): void {
        const text = (result.text || '').trim();
        if (!text) return;
        this.stats?.noteFinal(result.endSec);
        const timeline = this.timeline;
        const name = timeline && !timeline.isEmpty ? timeline.speakerFor(result.startSec, result.endSec, this.options.lagSeconds()) : null;
        // Handed on and not kept: the consent flow reads it as a reply or drops it.
        this.onHeard({ speaker: name && name !== 'Unknown' ? name : null, text });
    }
}
