/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { FastifyInstance } from 'fastify';
import stream from 'stream';

import {
    TranscriptEvent,
    TranscribeStreamingClient,
    StartStreamTranscriptionCommand,
    TranscriptResultStream,
    StartStreamTranscriptionCommandInput,
    LanguageCode,
    ContentRedactionType,
    Item,
    Result
} from '@aws-sdk/client-transcribe-streaming';

import { KinesisClient, PutRecordCommand } from '@aws-sdk/client-kinesis';
import { NodeHttpHandler } from '@smithy/node-http-handler';

import {
    CallStartEvent,
    CallCaptureContextEvent,
    CallEndEvent,
    CallRecordingEvent,
    CallVideoRecordingEvent,
    CallVideoKeyframeEvent,
    AddTranscriptSegmentEvent,
    SocketCallData,
    CallMetaData,
    ChannelSpeakerData,
    DiarizationSettings,
    CHANNEL_SYSTEM
} from './eventtypes';

import { transcriptChannelFor } from './channels';
import type { CaptureContext, TranscriptionContext } from './capture-context';
import { DEFAULT_REMOTE_SPEAKER_NAME, DEFAULT_SYSTEM_LABEL } from './speaker-fields';
import { pageSpeakersFor } from './speaker-fusion';
import { sessionEventFields, sessionSegment } from './meeting-session';

import {
    DEFAULT_MAX_SEGMENT_SECONDS,
    DEFAULT_MIN_RUN_SECONDS,
    DEFAULT_MIN_RUN_WORDS,
    RunThresholds,
    SpeakerRun,
    anyChannelDiarized,
    appendSpeakerLabel,
    buildSpeakerRuns,
    buildSpeakerWindows,
    describeRuns,
    diarizationEnabledFor,
    formatSpeakerLabel,
    runTranscript,
    selectEmittableWindows,
    speakerWindowOrigin
} from './diarization';

// Import from the concrete module (not the ../utils barrel): the barrel pulls
// in jwt-verifier, whose Cognito verifier is built at import time when
// USERPOOL_CLIENT_IDS is set and then needs a valid USERPOOL_ID, which offline
// tests that import this module do not provide.
import { normalizeErrorForLogging } from '../utils/common';
import { stringifyCallMetaData } from '../utils/log-redaction';
import { noteTranscriptSegment } from '../metrics/session';
import { meterTranscribeRequest, pcmSeconds } from '../metering';
import { TranscriptionSettings, getSessionSettings, isRedactionApplied } from './session-settings';

import dotenv from 'dotenv';
// dotenv v17 prints an "injected env" banner to stdout by default; quiet
// suppresses it to keep production logs clean.
dotenv.config({ quiet: true });

const AWS_REGION = process.env['AWS_REGION'] || 'us-east-1';
// The Amazon Transcribe options -- language, redaction, custom vocabulary and
// language model, the speaker-partitioning default -- are read per meeting from
// the Amazon Transcribe section of the Configuration page, with this task's
// environment as the fallback: see session-settings.ts.
// Every request is a two-channel stream, with channel identification on.
const TRANSCRIBE_CHANNELS = 2;
const kdsStreamName = process.env['KINESIS_STREAM_NAME'] || '';
// Minimum size for a run of same-speaker words to be split out as its own
// transcript segment; both must be cleared. Fitted to real recordings, where the
// spurious runs were consistently 1-2 words — so the WORD threshold does the
// filtering and the duration one only guards against very fast fragments.
// Overridable without a code change, so they can be re-tuned from the
// [DIARIZATION] log lines these thresholds produce.
const diarizationRunThresholds: RunThresholds = {
    minWords: parseInt(
        process.env['DIARIZATION_MIN_RUN_WORDS'] || String(DEFAULT_MIN_RUN_WORDS),
        10
    ),
    minSeconds: parseFloat(
        process.env['DIARIZATION_MIN_RUN_SECONDS'] || String(DEFAULT_MIN_RUN_SECONDS)
    ),
};
// Upper bound on how long the live transcript may hold one in-progress segment
// on a diarized channel. Transcribe caps results near 30s and never labels a
// partial, so without this the live view shows an unlabelled block for that long.
// 0 disables it and follows Transcribe's own result boundaries.
const diarizationMaxSegmentSeconds = parseFloat(
    process.env['DIARIZATION_MAX_SEGMENT_SECONDS'] || String(DEFAULT_MAX_SEGMENT_SECONDS)
);
const DEBUG = (process.env['DEBUG'] || 'false') === 'true';

// The Kinesis client sends HTTP/2 by default. A local deployment's stand-in for
// the stream (AWS_ENDPOINT_URL_KINESIS, docs/local-deployment.md) speaks
// HTTP/1.1, which PutRecord works over as well.
const kinesisClient = new KinesisClient({
    region: AWS_REGION,
    ...(process.env['AWS_ENDPOINT_URL_KINESIS'] ? { requestHandler: new NodeHttpHandler() } : {}),
});
const transcribeClient = new TranscribeStreamingClient({ region: AWS_REGION });

/**
 * Effective per-channel diarization settings for a call.
 *
 * Precedence: an EXPLICIT client flag always wins. Only when the client sent
 * neither flag do we fall back to the deployment default, applied to both
 * channels: the "Identify speakers within a channel by default" setting of the
 * Amazon Transcribe section, whose own default is the ShowSpeakerLabel stack
 * parameter. The caller reads it (see session-settings.ts) and passes it in.
 */
export const diarizationSettingsFor = (
    callMetaData: CallMetaData,
    deploymentDefault: boolean
): DiarizationSettings => {
    const clientSpecified =
        typeof callMetaData.diarizeSystemChannel === 'boolean' ||
        typeof callMetaData.diarizeMicChannel === 'boolean';
    if (clientSpecified) {
        return {
            diarizeSystemChannel: callMetaData.diarizeSystemChannel === true,
            diarizeMicChannel: callMetaData.diarizeMicChannel === true,
        };
    }
    return {
        diarizeSystemChannel: deploymentDefault,
        diarizeMicChannel: deploymentDefault,
    };
};

/**
 * Writes one event to the call data stream. Errors are logged and swallowed, so
 * a lost event never ends a call -- except with `rethrow`, for a caller that has
 * something to undo when the event was not written (the key frames, see
 * videokeyframes.ts).
 */
export const writeCallEvent = async (
    callEvent:
        | CallStartEvent
        | CallCaptureContextEvent
        | CallEndEvent
        | CallRecordingEvent
        | CallVideoRecordingEvent
        | CallVideoKeyframeEvent,
    server: FastifyInstance,
    { rethrow = false }: { rethrow?: boolean } = {}
) => {
    const putParams = {
        StreamName: kdsStreamName,
        PartitionKey: callEvent.CallId,
        Data: Buffer.from(JSON.stringify(callEvent)),
    };

    const putCmd = new PutRecordCommand(putParams);
    try {
        // MUST be awaited: without it the surrounding try/catch cannot catch a
        // rejection (e.g. ProvisionedThroughputExceededException), and Node's
        // default unhandled-rejection behaviour then kills the whole task —
        // dropping every concurrent call.
        await kinesisClient.send(putCmd);
        server.log.debug(
            `[${callEvent.EventType}]: ${callEvent.CallId} - Written ${
                callEvent.EventType
            } Event to KDS: ${stringifyCallMetaData(callEvent)}`
        );
    } catch (error) {
        server.log.debug(
            `[${callEvent.EventType}]: ${callEvent.CallId} - Error writing ${
                callEvent.EventType
            } Call Event to KDS : ${normalizeErrorForLogging(
                error
            )} Event: ${stringifyCallMetaData(callEvent)}`
        );
        if (rethrow) {
            throw error;
        }
    }
};

/**
 * The meeting's START event, which creates its record. `captureContext` is how
 * the meeting is captured and transcribed (capture-context.ts), stored on the
 * record with it. `Owner` is the verified caller the START set on the metadata
 * (start-identity.ts); `AgentId` is the microphone channel's speaker name.
 */
export const callStartEventFor = (callMetaData: CallMetaData, captureContext?: CaptureContext): CallStartEvent => ({
    EventType: 'START',
    CallId: callMetaData.callId,
    CustomerPhoneNumber: callMetaData.fromNumber || DEFAULT_REMOTE_SPEAKER_NAME,
    SystemPhoneNumber: callMetaData.toNumber || DEFAULT_SYSTEM_LABEL,
    AgentId: callMetaData.agentId,
    Owner: callMetaData.owner,
    CreatedAt: new Date().toISOString(),
    // The capture session, when the START was given one (meeting-session.ts):
    // a later session of an existing meeting reopens it.
    ...sessionEventFields(callMetaData),
    ...captureContext,
    AccessToken: callMetaData.accessToken,
    IdToken: callMetaData.idToken,
    RefreshToken: callMetaData.refreshToken,
});

export const writeCallStartEvent = async (
    callMetaData: CallMetaData,
    server: FastifyInstance,
    captureContext?: CaptureContext
): Promise<void> => {
    await writeCallEvent(callStartEventFor(callMetaData, captureContext), server);
};

/**
 * The meeting record's transcription fields again, for a meeting transcribed by
 * another engine than the one its START event named.
 */
export const writeCaptureContextEvent = async (
    callMetaData: CallMetaData,
    context: TranscriptionContext,
    server: FastifyInstance
): Promise<void> => {
    const event: CallCaptureContextEvent = {
        EventType: 'UPDATE_CAPTURE_CONTEXT',
        CallId: callMetaData.callId,
        ...context,
        AccessToken: callMetaData.accessToken,
        IdToken: callMetaData.idToken,
        RefreshToken: callMetaData.refreshToken,
    };
    await writeCallEvent(event, server);
};

export const writeCallEndEvent = async (
    callMetaData: CallMetaData,
    server: FastifyInstance
): Promise<void> => {
    const callEndEvent: CallEndEvent = {
        EventType: 'END',
        CallId: callMetaData.callId,
        CustomerPhoneNumber: callMetaData.fromNumber || DEFAULT_REMOTE_SPEAKER_NAME,
        SystemPhoneNumber: callMetaData.toNumber || DEFAULT_SYSTEM_LABEL,
        ...sessionEventFields(callMetaData),
        AccessToken: callMetaData.accessToken,
        IdToken: callMetaData.idToken,
        RefreshToken: callMetaData.refreshToken,
    };
    await writeCallEvent(callEndEvent, server);
};

export const writeCallRecordingEvent = async (
    callMetaData: CallMetaData,
    recordingUrl: string,
    server: FastifyInstance,
    options: { additional?: boolean } = {}
): Promise<void> => {
    const callRecordingEvent: CallRecordingEvent = {
        EventType: 'ADD_S3_RECORDING_URL',
        CallId: callMetaData.callId,
        RecordingUrl: recordingUrl,
        // The session the recording belongs to: the link is written after the
        // session's END, when the meeting may already be in a later session.
        ...sessionEventFields(callMetaData),
        // A further recording of the session: listed beside its first, which
        // stays the meeting's RecordingUrl.
        ...(options.additional ? { AdditionalRecording: true } : {}),
        AccessToken: callMetaData.accessToken,
        IdToken: callMetaData.idToken,
        RefreshToken: callMetaData.refreshToken,
    };
    await writeCallEvent(callRecordingEvent, server);
};

export const writeCallVideoRecordingEvent = async (
    callMetaData: CallMetaData,
    videoRecordingUrl: string,
    server: FastifyInstance
): Promise<void> => {
    const callVideoRecordingEvent: CallVideoRecordingEvent = {
        EventType: 'ADD_S3_VIDEO_RECORDING_URL',
        CallId: callMetaData.callId,
        VideoRecordingUrl: videoRecordingUrl,
        // The session the recording belongs to, as the Virtual Participant
        // names it; the call event processor files the link under it.
        ...sessionEventFields(callMetaData),
        AccessToken: callMetaData.accessToken,
        IdToken: callMetaData.idToken,
        RefreshToken: callMetaData.refreshToken,
    };
    await writeCallEvent(callVideoRecordingEvent, server);
};

/**
 * Maximum bytes per Transcribe `AudioChunk`.
 *
 * The audio source is iterated with `for await`, so a chunk is whatever Node's
 * opportunistic read returns — not a fixed frame. Whenever the read loop starts
 * late or stalls, the queued audio comes out as one large buffer and Transcribe
 * rejects the request with "Your stream is too big. Reduce the frame size and try
 * your request again.", which aborts transcription for the rest of the meeting.
 *
 * That is exactly what a MicroVM ASR acquisition does: it delays the start of the
 * Transcribe consumer by seconds, so a fallback to Amazon Transcribe would open
 * with an oversized frame and never recover.
 *
 * 16 KB = 512 ms at 16 kHz mono PCM16. Kept in sync with MAX_AUDIO_CHUNK_BYTES in
 * the Virtual Participant scribe (scribe.ts), which fixed the same failure for
 * ffmpeg-sourced audio (GitHub #536).
 */
export const MAX_AUDIO_CHUNK_BYTES = 16 * 1024;

/**
 * Split a PCM buffer into frames no larger than `maxBytes`.
 *
 * Slices rather than drops: every byte is forwarded, in order, so no audio is
 * lost. Buffers already within the limit pass through uncopied.
 */
export const frameAudioChunk = (
    chunk: Buffer,
    maxBytes: number = MAX_AUDIO_CHUNK_BYTES
): Buffer[] => {
    if (chunk.length <= maxBytes) {
        return [chunk];
    }
    const frames: Buffer[] = [];
    for (let offset = 0; offset < chunk.length; offset += maxBytes) {
        frames.push(chunk.subarray(offset, Math.min(offset + maxBytes, chunk.length)));
    }
    return frames;
};

/**
 * One Transcribe request's view of the meeting's shared audio stream.
 *
 * Each request reads the shared source through a sink of its own, so closing a
 * request never destroys the source the WebSocket handler keeps writing into.
 * The tap also counts every byte that left the source for this request, which
 * is the request's share of the meeting's audio: bytes it sent, and bytes still
 * in its sink when it ended, which no later request will see either. The next
 * request's audio starts right after them, so that count, not the last word
 * Transcribe returned, is where the next request's clock starts.
 */
export interface AudioTap {
    readonly sink: stream.PassThrough;
    /** Detach from the source (idempotent) and return the bytes this tap took from it. */
    close(): number;
}

export const openAudioTap = (source: stream.Readable, endWithSource = false): AudioTap => {
    const sink = new stream.PassThrough();
    let bytes = 0;
    let closed = false;
    // Sees each chunk as the source hands it to the pipe below. Removed along
    // with the pipe, which leaves the source paused, so audio that arrives
    // between two requests waits in the source for the next one.
    const count = (chunk: Buffer): void => {
        bytes += chunk.length;
    };
    source.on('data', count);
    // A live meeting's source outlives every request, so ending it must not end
    // a request's sink. The one exception is a request for the audio held for a
    // meeting that has already ended (heldAudioOnly): there the source's end is
    // the end of that request's audio.
    source.pipe(sink, { end: endWithSource });
    return {
        sink,
        close: (): number => {
            if (!closed) {
                closed = true;
                source.unpipe(sink);
                source.off('data', count);
                sink.destroy();
            }
            return bytes;
        },
    };
};

/**
 * Resolves true once the meeting's audio stream holds audio for a request, or
 * false if the meeting ends first. A request opened with no audio coming (a session held for its
 * client to reconnect) is closed by Amazon Transcribe after its idle timeout
 * and billed at the request minimum, so it is not opened until there is audio.
 */
export const waitForAudio = async (
    source: stream.Readable,
    isEnded: () => boolean,
    pollMs = 200
): Promise<boolean> => {
    while (source.readableLength === 0) {
        if (isEnded() || source.destroyed) {
            return false;
        }
        await new Promise((resolve) => setTimeout(resolve, pollMs));
    }
    return !isEnded();
};

/**
 * Where the next Transcribe request's clock starts on the meeting's timeline:
 * this request's start plus the duration of the audio it took. Transcribe's
 * item times restart at 0 with every request, and the audio recording holds
 * every byte, so this is what keeps the two in step.
 */
export const nextRequestTimeOffset = (
    timeOffsetSeconds: number,
    bytesTaken: number,
    sampleRate: number
): number => timeOffsetSeconds + pcmSeconds(bytesTaken, sampleRate, TRANSCRIBE_CHANNELS);

// True when a Transcribe streaming error indicates the SessionId we tried to
// resume is no longer valid (expired / closed / unknown), so the next attempt
// must start a fresh session rather than reuse the stale id. Kept in sync with
// the equivalent check in the Virtual Participant scribe (scribe.ts).
const isStaleSessionError = (error: unknown): boolean => {
    const err = error as { name?: string; message?: string };
    const message = (err?.message ?? '').toLowerCase();
    // Require the word "session" on every message-based match: otherwise
    // unrelated errors that merely contain "has expired" (e.g. the STS
    // "security token ... has expired" credential error) would be misread as a
    // stale SessionId and needlessly discard a still-valid session.
    return (
        (message.includes('session') &&
            (message.includes('expired') ||
                message.includes('not found') ||
                message.includes('invalid'))) ||
        err?.name === 'SessionExpiredException'
    );
};

/**
 * Lays a meeting's Amazon Transcribe options onto a streaming request: the
 * language or language identification, redaction where it applies, and the
 * custom vocabulary and language model when one is named.
 */
export const applyTranscribeOptions = (
    tsParams: StartStreamTranscriptionCommandInput,
    transcription: TranscriptionSettings
): void => {
    const identifying =
        transcription.languageCode === 'identify-language' ||
        transcription.languageCode === 'identify-multiple-languages';
    if (transcription.languageCode === 'identify-language') {
        tsParams.IdentifyLanguage = true;
    } else if (transcription.languageCode === 'identify-multiple-languages') {
        tsParams.IdentifyMultipleLanguages = true;
    } else {
        tsParams.LanguageCode = transcription.languageCode as LanguageCode;
    }
    if (identifying && transcription.languageOptions) {
        tsParams.LanguageOptions =
            transcription.languageOptions.replace(/\s/g, '');
        if (transcription.preferredLanguage !== 'None') {
            tsParams.PreferredLanguage =
                transcription.preferredLanguage as LanguageCode;
        }
    }

    if (isRedactionApplied(transcription)) {
        tsParams.ContentRedactionType = transcription.contentRedactionType as ContentRedactionType;
        if (transcription.piiEntityTypes) {
            tsParams.PiiEntityTypes = transcription.piiEntityTypes;
        }
    }
    if (transcription.customVocabularyName) {
        tsParams.VocabularyName = transcription.customVocabularyName;
    }
    if (transcription.customLanguageModelName) {
        tsParams.LanguageModelName = transcription.customLanguageModelName;
    }
};

/** Bytes waiting in a meeting's audio stream that no request has taken yet. */
export const heldAudioBytes = (source: stream.Readable | undefined): number => {
    if (!source) {
        return 0;
    }
    const writable = (source as unknown as { writableLength?: number }).writableLength ?? 0;
    return source.readableLength + writable;
};

export interface TranscribeStartOptions {
    /**
     * The meeting has already ended, while another engine was starting for it
     * (an ASR MicroVM that could not be acquired in time or at all). Its audio
     * stream still holds what the client sent meanwhile: that audio is sent in
     * one request, which ends with it, and no further request is opened.
     */
    heldAudioOnly?: boolean;
}

export const startTranscribe = async (
    socketCallMap: SocketCallData,
    server: FastifyInstance,
    options: TranscribeStartOptions = {}
) => {
    const callMetaData = socketCallMap.callMetadata;
    const audioInputStream = socketCallMap.audioInputStream;
    // Taken by the first request only; every later attempt is an ordinary one,
    // which a meeting that has ended does not open.
    let heldAudioRequestPending = options.heldAudioOnly === true;
    // Resolved ONCE per call, not per Transcribe session: a meeting keeps the
    // options it started with across every reconnect, so a change saved on the
    // Configuration page mid-meeting cannot change its language or redaction
    // part way through.
    const { transcription } = socketCallMap.sessionSettings ?? (await getSessionSettings(server.log));
    const redactionApplied = isRedactionApplied(transcription);
    if (transcription.contentRedactionEnabled && !redactionApplied) {
        // Redaction is privacy-bearing, so a request for it that cannot be met
        // is said out loud rather than left to a redaction=false further down.
        server.log.warn(
            `[TRANSCRIBING]: [${callMetaData.callId}] - Redaction is on, but Amazon Transcribe does not redact ` +
                `${transcription.languageCode} while streaming (only en-US, en-AU, en-GB and es-US); this meeting ` +
                'is transcribed without redaction.'
        );
    }
    server.log.info(
        `[TRANSCRIBING]: [${callMetaData.callId}] - Amazon Transcribe options: language=${transcription.languageCode}` +
            `, redaction=${redactionApplied}, vocabulary=${transcription.customVocabularyName || 'none'}` +
            `, languageModel=${transcription.customLanguageModelName || 'none'}`
    );
    // Resolved ONCE per call too: the settings come from the START frame, with
    // the deployment default beneath them, and must survive every reconnect.
    const diarization = diarizationSettingsFor(callMetaData, transcription.showSpeakerLabel);
    server.log.info(
        `[DIARIZATION]: [${callMetaData.callId}] - Speaker partitioning: system/meeting channel (${CHANNEL_SYSTEM})=${
            diarization.diarizeSystemChannel === true
        }, microphone channel=${diarization.diarizeMicChannel === true}` +
            `, split thresholds: minWords=${diarizationRunThresholds.minWords}` +
            ` minSeconds=${diarizationRunThresholds.minSeconds}` +
            ` maxSegmentSeconds=${diarizationMaxSegmentSeconds}`
    );
    // MAX_RETRIES bounds *consecutive* failures, not cumulative ones over the
    // life of the meeting (see HEALTHY_SESSION_MS below). A session that has
    // streamed successfully resets the counter, so a long meeting is not
    // aborted merely because it accumulated a handful of transient
    // reconnects spread across an hour (GitHub #292).
    const MAX_RETRIES = 5;
    // A session that ran at least this long is treated as "healthy" — the next
    // restart starts from retryCount 0. Note: duration only. We deliberately do
    // NOT count "received at least one transcript event" as healthy: a session
    // that Transcribe accepts, emits a single event on, then closes almost
    // immediately would otherwise reset the counter every time and reconnect
    // forever, hammering StartStreamTranscription in a tight loop that never
    // reaches MAX_RETRIES.
    const HEALTHY_SESSION_MS = 10_000;
    // Backoff between consecutive failed restarts (linear, capped).
    const RETRY_BACKOFF_MS = 2_000;
    const MAX_BACKOFF_MS = 10_000;
    // Floor applied to EVERY reconnect (even a healthy retryCount==0 one) so a
    // rapid clean-close/reopen cycle can never become a 0ms hot loop.
    const MIN_BACKOFF_MS = 500;
    let sessionId: string | undefined;

    // Amazon Transcribe streaming timestamps (Item.StartTime / EndTime) are
    // relative to the audio sent in EACH StartStreamTranscription request and
    // reset to 0 on every (re)connect — reusing SessionId does NOT resume the
    // timeline (it is only an identifier). So each time we reconnect we carry a
    // cumulative offset (seconds): the duration of the audio the earlier
    // requests took (see openAudioTap). That keeps the transcript monotonic
    // (GitHub #292) and on the audio recording's clock. The last segment's end
    // time would not: it leaves out the silence after the last word and the
    // audio still in flight when a request ended, so every reconnect would put
    // the rest of the transcript earlier than the recording.
    const startTranscribeSession = async (retryCount = 0, timeOffsetSeconds = 0): Promise<void> => {
        // Stop retrying once the call has legitimately ended (socket closed /
        // end event) — otherwise we'd spin forever after a normal hang-up.
        const heldAudioOnly = heldAudioRequestPending;
        heldAudioRequestPending = false;
        if (heldAudioOnly) {
            const held = heldAudioBytes(audioInputStream);
            // A capture discarded for consent has its stream destroyed: none of
            // its audio is transcribed.
            if (!audioInputStream || audioInputStream.destroyed || socketCallMap.discarded || held === 0) {
                server.log.info(`[TRANSCRIBING]: [${callMetaData.callId}] - Call ended with no audio held for transcription.`);
                return;
            }
            server.log.info(
                `[TRANSCRIBING]: [${callMetaData.callId}] - Call ended while its transcription engine was starting; ` +
                    `transcribing the ${pcmSeconds(held, callMetaData.samplingRate, TRANSCRIBE_CHANNELS).toFixed(1)}s of audio held for it.`
            );
        } else if (socketCallMap.ended) {
            server.log.info(`[TRANSCRIBING]: [${callMetaData.callId}] - Call ended; not (re)starting transcription session.`);
            return;
        }
        if (retryCount >= MAX_RETRIES) {
            server.log.error(`[TRANSCRIBING]: [${callMetaData.callId}] - Max consecutive retries (${MAX_RETRIES}) reached. Aborting transcription.`);
            return;
        }

        // Audio waits in the shared stream between requests, so this reads its
        // buffer without taking anything from it.
        const waitStartMs = Date.now();
        if (!heldAudioOnly && audioInputStream && !(await waitForAudio(audioInputStream, () => socketCallMap.ended))) {
            server.log.info(`[TRANSCRIBING]: [${callMetaData.callId}] - Call ended while waiting for audio; not (re)starting transcription session.`);
            return;
        }
        if (Date.now() - waitStartMs >= 1000) {
            server.log.info(
                `[TRANSCRIBING]: [${callMetaData.callId}] - Audio resumed after ${Date.now() - waitStartMs} ms; opening the Transcribe request.`
            );
        }
        const attemptStartMs = Date.now();
        // This attempt's own reader of the shared audio stream. Opened before
        // the request so its byte count covers everything this attempt takes.
        const tap = audioInputStream ? openAudioTap(audioInputStream, heldAudioOnly) : undefined;
        if (heldAudioOnly) {
            // Nothing more is written to an ended meeting's stream: ending it
            // flushes what it holds into the tap, whose end ends the request.
            audioInputStream?.end();
        }
        // Audio bytes this attempt's request carried, and whether the request was
        // accepted at all: Transcribe bills an accepted request for the seconds of
        // audio it was sent (15-second minimum), and nothing for one it refused.
        // Metered once per attempt, before any reconnect, so a long meeting's
        // usage is on record as it goes rather than only at the end.
        let attemptAudioBytes = 0;
        let attemptAccepted = false;
        let attemptMetered = false;
        const meterAttempt = async (): Promise<void> => {
            if (attemptMetered || !attemptAccepted) {
                return;
            }
            attemptMetered = true;
            await meterTranscribeRequest(
                callMetaData.callId,
                pcmSeconds(attemptAudioBytes, callMetaData.samplingRate, TRANSCRIBE_CHANNELS),
                {
                    redaction: redactionApplied,
                    customLanguageModel: Boolean(transcription.customLanguageModelName),
                    channels: TRANSCRIBE_CHANNELS,
                    logger: server.log,
                }
            );
        };
        // Highest absolute segment EndTime observed during this attempt, for the
        // reconnect log line only; the next offset comes from the audio taken.
        let observedMaxEndTime = timeOffsetSeconds;
        const nextOffset = (): number =>
            nextRequestTimeOffset(timeOffsetSeconds, tap?.close() ?? 0, callMetaData.samplingRate);
        // Recompute retryCount for the *next* attempt: reset to 0 if this
        // attempt was healthy (ran long enough), otherwise increment.
        // Centralised so both the clean-close and the error paths stay
        // consistent.
        const nextRetryCount = (): number => {
            const healthy = Date.now() - attemptStartMs >= HEALTHY_SESSION_MS;
            return healthy ? 0 : retryCount + 1;
        };
        // Always wait at least MIN_BACKOFF_MS between reconnects — even a
        // healthy (attempt==0) reconnect — so a rapid clean-close/reopen cycle
        // cannot spin into a tight loop.
        const backoff = async (attempt: number): Promise<void> => {
            const delay = Math.max(
                MIN_BACKOFF_MS,
                Math.min(attempt * RETRY_BACKOFF_MS, MAX_BACKOFF_MS)
            );
            await new Promise((resolve) => setTimeout(resolve, delay));
        };

        try {
            server.log.debug(
                `[${callMetaData.callEvent}]: [${
                    callMetaData.callId
                }] - Starting transcribe:  ${stringifyCallMetaData(callMetaData)}`
            );

            const transcribeInput = async function* () {
                if (tap == undefined) {
                    server.log.error(
                        `[TRANSCRIBING]: [${callMetaData.callId}] - audioInputStream undefined`
                    );
                    return;
                }
                // Do NOT iterate the shared audioInputStream directly. A
                // for-await over it propagates .return() (Node's
                // destroyOnReturn default) when THIS session's generator is
                // closed — which happens every time Transcribe closes the
                // result stream and we reconnect. That would destroy the single
                // audioInputStream the WebSocket handler keeps writing into,
                // throwing "Cannot call write after a stream was destroyed" and
                // breaking every subsequent reconnect. Instead iterate this
                // session's own sink (openAudioTap), and on teardown detach and
                // destroy only the sink; the shared source survives for the next
                // session. Audio that arrives during the brief reconnect gap
                // buffers in the source and flows to the next session.
                try {
                    for await (const chunk of tap.sink) {
                        // Never yield a chunk Transcribe would reject as too big
                        // (see frameAudioChunk): audio queued while this consumer
                        // was starting arrives as one large buffer.
                        for (const frame of frameAudioChunk(chunk)) {
                            attemptAudioBytes += frame.length;
                            yield { AudioEvent: { AudioChunk: frame } };
                        }
                    }
                } finally {
                    tap.close();
                }
            };

            let tsStream;

            const tsParams: StartStreamTranscriptionCommandInput = {
                MediaSampleRateHertz: callMetaData.samplingRate,
                MediaEncoding: 'pcm',
                AudioStream: transcribeInput(),
            };

            if (sessionId) {
                tsParams.SessionId = sessionId;
                server.log.info(
                    `[TRANSCRIBING]: [${
                        callMetaData.callId
                    }] - Retry Transcribe streaming attempt ${retryCount} - use existing sessionId: ${sessionId}`
                );
            } else {
                server.log.info(
                    `[TRANSCRIBING]: [${
                        callMetaData.callId
                    }] - Initializing Transcribe streaming - no existing sessionId`
                );  
            }

            applyTranscribeOptions(tsParams, transcription);

            tsParams.EnableChannelIdentification = true;
            tsParams.NumberOfChannels = 2;
            // ShowSpeakerLabel is a STREAM-level flag, so it goes on as soon
            // as EITHER channel wants diarization; writeTranscriptionSegment
            // then applies the labels only to the channel(s) that opted in.
            // Measured: enabling it does not change segmentation or accuracy
            // on the other channel, so the asymmetric cases cost nothing.
            // Note there is no MaxSpeakerLabels in the streaming API (batch
            // only) — speaker count is not tunable here.
            if (anyChannelDiarized(diarization)) {
                tsParams.ShowSpeakerLabel = true;
            }
            server.log.debug(
                `[TRANSCRIBING]: [${
                    callMetaData.callId
                }] -Transcribe StartStreamTranscriptionCommand args: ${JSON.stringify(
                    tsParams
                )}`
            );
            const response = await transcribeClient.send(
                new StartStreamTranscriptionCommand(tsParams)
            );
            sessionId = response.SessionId;
            attemptAccepted = true;
            server.log.debug(
                `[TRANSCRIBING]: [${callMetaData.callId}] === Received Initial response from Transcribe. Session Id: ${sessionId} ===`
            );

            const outputTranscriptStream: AsyncIterable<TranscriptResultStream> | undefined =
                response.TranscriptResultStream;

            if (outputTranscriptStream) {
                tsStream = stream.Readable.from(outputTranscriptStream);
            }

            if (tsStream) {
                for await (const event of tsStream) {
                    if (event.TranscriptEvent) {
                        const segmentMaxEndTime = await writeTranscriptionSegment(
                            event.TranscriptEvent,
                            callMetaData,
                            server,
                            timeOffsetSeconds,
                            diarization
                        );
                        if (segmentMaxEndTime > observedMaxEndTime) {
                            observedMaxEndTime = segmentMaxEndTime;
                        }
                    }
                }
            } else {
                throw new Error('Transcribe stream is empty');
            }
            await meterAttempt();

            // The results stream completed WITHOUT throwing. Amazon Transcribe
            // closes the HTTP/2 stream server-side on its own schedule (idle
            // behaviour, session duration limits, transient server close) — the
            // `for await` above then simply ends. Previously this returned and
            // transcription stopped permanently while the client kept streaming
            // audio into a dead pipe (GitHub #292). Unless the call has ended,
            // treat an unexpected clean close as a reconnect.
            const offset = nextOffset();
            if (!socketCallMap.ended) {
                const next = nextRetryCount();
                server.log.info(
                    `[TRANSCRIBING]: [${callMetaData.callId}] - Transcribe result stream closed unexpectedly; reconnecting. Retry count: ${next}, timeOffset: ${offset.toFixed(2)}s (last segment ended at ${observedMaxEndTime.toFixed(2)}s)`
                );
                await backoff(next);
                await startTranscribeSession(next, offset);
            }
        } catch (error) {
            server.log.error(
                `[TRANSCRIBING]: [${
                    callMetaData.callId
                }] - Error in transcription session: ${normalizeErrorForLogging(error)}`
            );
            await meterAttempt();
            // A reused SessionId can be rejected once Transcribe has closed the
            // session server-side (e.g. "session ... has expired" / not found).
            // Reusing a stale id then fails every retry until MAX_RETRIES aborts
            // the whole meeting. Detect that class of error and drop the id so
            // the next attempt starts a FRESH session; the cumulative time
            // offset (below) keeps the transcript timeline continuous.
            if (isStaleSessionError(error)) {
                server.log.warn(
                    `[TRANSCRIBING]: [${callMetaData.callId}] - Transcribe SessionId '${sessionId}' is stale/expired; starting a fresh session on retry.`
                );
                sessionId = undefined;
            }
            const offset = nextOffset();
            const next = nextRetryCount();
            server.log.info(`[TRANSCRIBING]: [${callMetaData.callId}] - Attempting to restart session. Retry count: ${next}, timeOffset: ${offset.toFixed(2)}s (last segment ended at ${observedMaxEndTime.toFixed(2)}s)`);
            await backoff(next);
            await startTranscribeSession(next, offset);
        }
    };

    // Audio dropped from the front of the stream while an ASR MicroVM was
    // being acquired (heldAudioDroppedBytes) is in the recording but reaches no
    // request, so the first request's clock starts after it.
    await startTranscribeSession(
        0,
        pcmSeconds(socketCallMap.heldAudioDroppedBytes ?? 0, callMetaData.samplingRate, TRANSCRIBE_CHANNELS)
    );
};

interface Segment {
    SegmentId: string;
    /** Final speaker string, already carrying any `(spk_N)` suffix. */
    Speaker: string;
    StartTime: number;
    EndTime: number;
    Transcript: string;
    /**
     * Per-segment partial flag. Usually just the result's own IsPartial, but a
     * diarized channel can settle an EARLY window of a still-partial result (see
     * buildSpeakerWindows), which bounds how long the live view can hold one
     * unlabelled block.
     */
    IsPartial?: boolean;
}

/**
 * Split one result into a segment per speaker turn, for a channel that has
 * diarization enabled.
 *
 * A single Transcribe result routinely spans several turns in natural
 * conversation (30s results with four turns are normal), and the turn structure
 * only exists in the per-item labels — so it has to be recovered here. Runs
 * shorter than the thresholds are absorbed into their neighbour first, because
 * single-word label flips are common and splitting on them would fragment
 * utterances. See the header of diarization.ts for the measurements behind this.
 *
 * Segment ids are keyed on Transcribe's own `ResultId` plus the run index, which
 * is what keeps a partial and its final aligned: partials carry NO labels, so a
 * partial is always a single run with index 0 and is cleanly replaced by the
 * final's first piece, while later pieces arrive as new segments. Keying on
 * anything derived from the label would orphan the partial.
 */
function buildDiarizedSegments(
    speakerName: string,
    result: Result,
    channelId: string,
    callMetadata: CallMetaData,
    server: FastifyInstance,
    timeOffsetSeconds: number
): Record<string, Segment> {
    const items = result.Alternatives?.[0]?.Items ?? [];
    const rawRuns = buildSpeakerRuns(items);
    const isPartial = result.IsPartial === true;
    const resultId = result.ResultId ?? `${channelId}-${result.StartTime ?? 0}`;
    const progress = windowProgressFor(callMetadata, channelId, resultId);
    // Pin the window anchor the first time this result carries any words, and
    // reuse it for every later event. Deriving it per event would let the anchor
    // drift if Transcribe revises the first item's timestamp, moving a
    // boundary-adjacent item into another window, changing its segment id, and
    // orphaning the previous id — which stays marked partial and is therefore
    // dropped from summaries by fetch_transcript while still showing in the UI.
    if (progress.origin === undefined && items.some((i) => i.Type === 'pronunciation')) {
        progress.origin = speakerWindowOrigin(items);
    }
    const windows = buildSpeakerWindows(
        items,
        !isPartial,
        diarizationRunThresholds,
        diarizationMaxSegmentSeconds,
        progress.origin
    );

    const selection = selectEmittableWindows(windows, isPartial, progress.settledEmitted);
    progress.settledEmitted = selection.settledEmitted;
    const segments: Record<string, Segment> = {};
    // The meeting audio is named after who the page showed during each turn, or
    // the attendee its voice has been proven to (speaker-fusion.ts). Labels
    // restart with each Transcribe session, and each has its own offset.
    const pageSpeakers = channelId === CHANNEL_SYSTEM ? pageSpeakersFor(callMetadata) : undefined;
    const speakerOf = (run: SpeakerRun): string =>
        pageSpeakers === undefined
            ? appendSpeakerLabel(speakerName, run.label)
            : pageSpeakers.nameRow({
                session: `transcribe-${timeOffsetSeconds}`,
                label: run.label,
                startTime: run.startTime + timeOffsetSeconds,
                endTime: run.endTime + timeOffsetSeconds,
                isPartial,
                fallbackName: speakerName,
            }).speaker;
    for (const window of selection.emit) {
        window.runs.forEach((run, runIndex) => {
            // Window and run index both derive from item timestamps, so a given
            // item keeps the same id from partial to final.
            const segmentId = `${resultId}-${channelId}-w${window.index}-r${runIndex}`;
            segments[segmentId] = {
                SegmentId: segmentId,
                Speaker: speakerOf(run),
                StartTime: run.startTime + timeOffsetSeconds,
                EndTime: run.endTime + timeOffsetSeconds,
                Transcript: runTranscript(run),
                IsPartial: !window.settled,
            };
        });
    }

    recordDiarizationDiagnostics(callMetadata, server, channelId, result, rawRuns.length, items);

    // One line per FINAL result, at info: this is the record needed to re-tune
    // the thresholds from a real meeting, and it is low volume (a handful per
    // minute of audio). Transcript text is deliberately left to debug.
    const emitted = Object.values(segments);
    const settledCount = emitted.filter((s) => s.IsPartial !== true).length;
    const runCount = windows.reduce((n, w) => n + w.runs.length, 0);
    const rawRunCount = windows.reduce((n, w) => n + w.rawRunCount, 0);
    const summary =
        `[DIARIZATION]: [${callMetadata.callId}] - ${channelId} result ${resultId.slice(0, 8)}` +
        ` ${isPartial ? 'partial' : 'final'}: runs [${describeRuns(rawRuns)}]` +
        ` -> ${windows.length} window(s), ${runCount} segment(s)` +
        ` [${windows.map((w) => w.runs.map((r) => r.label ?? 'unlabelled').join(', ')).join(' | ')}]` +
        (rawRunCount > runCount ? ` (absorbed ${rawRunCount - runCount})` : '') +
        (isPartial && settledCount > 0 ? `, ${settledCount} settled early` : '');
    if (!isPartial) {
        server.log.info(summary);
    } else if (windows.length > progress.logged) {
        // A partial only reaches info the FIRST time it crosses into a new window
        // — that is the state change worth seeing. Logging every partial would be
        // a couple of lines per second for the rest of the result.
        progress.logged = windows.length;
        server.log.info(summary);
    } else {
        server.log.debug(summary);
    }
    if (DEBUG) {
        for (const segment of emitted) {
            server.log.debug(
                `[DIARIZATION]: [${callMetadata.callId}] - ${channelId} ${segment.SegmentId}` +
                    ` partial=${segment.IsPartial === true} ${segment.Speaker}` +
                    ` [${segment.StartTime.toFixed(2)}-${segment.EndTime.toFixed(2)}] ${segment.Transcript}`
            );
        }
        server.log.debug(
            `[DIARIZATION]: [${callMetadata.callId}] - ${channelId} item labels: ` +
                items
                    .map((i) => `${i.Content ?? ''}[${formatSpeakerLabel(i.Speaker) ?? '-'}]`)
                    .join(' ')
        );
    }
    return segments;
}

/**
 * Per-channel progress through the CURRENT result's windows.
 *
 * Two jobs, both about not repeating ourselves while a result is still partial:
 *  - `settledEmitted` is a high-water mark of settled windows already written, so
 *    an early window is written ONCE rather than re-written on every subsequent
 *    partial (which is a couple of Kinesis records per second per segment);
 *  - `logged` throttles the info-level diagnostic to one line per window boundary.
 *
 * Keyed by channel and reset whenever the result id changes, so it cannot grow
 * with the length of the meeting.
 */
function windowProgressFor(
    callMetadata: CallMetaData,
    channelId: string,
    resultId: string
): { resultId: string; settledEmitted: number; logged: number; origin?: number } {
    if (!callMetadata.diarizationDiagnostics) {
        callMetadata.diarizationDiagnostics = { finals: 0, labelled: 0, warned: false };
    }
    const diag = callMetadata.diarizationDiagnostics;
    if (!diag.windowMarks) {
        diag.windowMarks = {};
    }
    const existing = diag.windowMarks[channelId];
    if (existing && existing.resultId === resultId) {
        return existing;
    }
    // logged starts at 1: a result that has not yet crossed a window boundary is
    // ordinary, so only the SECOND window onwards is an info-level event.
    const fresh: { resultId: string; settledEmitted: number; logged: number; origin?: number } =
        { resultId, settledEmitted: 0, logged: 1 };
    diag.windowMarks[channelId] = fresh;
    return fresh;
}

/**
 * Track whether Transcribe is actually returning labels, and warn ONCE per call
 * if it never does.
 *
 * Speaker partitioning is gated per language: on an unsupported language the API
 * accepts `ShowSpeakerLabel` and simply returns no labels, so the feature
 * silently does nothing. Without this the only symptom is an absence, which is
 * exactly what nobody notices.
 */
function recordDiarizationDiagnostics(
    callMetadata: CallMetaData,
    server: FastifyInstance,
    channelId: string,
    result: Result,
    runCount: number,
    items: Item[]
): void {
    if (result.IsPartial === true) {
        return; // only finals carry labels, so only finals are evidence
    }
    if (!callMetadata.diarizationDiagnostics) {
        callMetadata.diarizationDiagnostics = { finals: 0, labelled: 0, warned: false };
    }
    const diag = callMetadata.diarizationDiagnostics;
    diag.finals += 1;
    if (items.some((i) => formatSpeakerLabel(i.Speaker) !== undefined)) {
        diag.labelled += 1;
    }
    const NO_LABEL_WARN_AFTER_FINALS = 3;
    if (!diag.warned && diag.labelled === 0 && diag.finals >= NO_LABEL_WARN_AFTER_FINALS) {
        diag.warned = true;
        server.log.warn(
            `[DIARIZATION]: [${callMetadata.callId}] - Speaker partitioning is enabled for ${channelId}` +
                ` but Amazon Transcribe has returned NO speaker labels across ${diag.finals} final` +
                ' results. Speaker partitioning is not supported for every transcription language —' +
                ' check the language in the Amazon Transcribe section of the Configuration page.' +
                ' Segments will carry unlabelled speaker names.' +
                ` (runs seen: ${runCount})`
        );
    }
}

export interface TranscriptSegmentRecord {
    SegmentId: string;
    Channel: string;
    StartTime: number;
    EndTime: number;
    Transcript: string;
    IsPartial: boolean;
    Speaker: string;
    /** The identified language of the result the segment came from; see AddTranscriptSegmentEvent. */
    LanguageCode?: string;
}

/**
 * The language Amazon Transcribe identified for a result, or undefined when it
 * names none. A result carries `LanguageCode` only when the stream asked for
 * language identification (identify-language or identify-multiple-languages);
 * with a fixed language it is absent, and so is the field on the segment.
 */
export const resultLanguageCode = (result: Pick<Result, 'LanguageCode'>): string | undefined => {
    const code = typeof result.LanguageCode === 'string' ? result.LanguageCode.trim() : '';
    return code || undefined;
};

// Shared by every transcription engine (Amazon Transcribe and the MicroVM ASR),
// so both produce identical ADD_TRANSCRIPT_SEGMENT records downstream.
export const writeSegmentToKds = async (
    segment: TranscriptSegmentRecord,
    callMetadata: CallMetaData,
    server: FastifyInstance
): Promise<void> => {
    const now = new Date().toISOString();
    // On the meeting's timeline: a later session of a continued meeting starts
    // after the earlier ones, and its ids are its own (meeting-session.ts).
    const placed = sessionSegment(segment, callMetadata);
    const kdsObject: AddTranscriptSegmentEvent = {
        EventType: 'ADD_TRANSCRIPT_SEGMENT',
        CallId: callMetadata.callId,
        Channel: segment.Channel,
        SegmentId: placed.SegmentId,
        StartTime: placed.StartTime,
        EndTime: placed.EndTime,
        Transcript: segment.Transcript,
        IsPartial: segment.IsPartial,
        CreatedAt: now,
        UpdatedAt: now,
        Sentiment: undefined,
        TranscriptEvent: undefined,
        Speaker: segment.Speaker,
        // Left out rather than null when unknown, so a record from a meeting
        // with a fixed language is the same as before.
        ...(segment.LanguageCode ? { LanguageCode: segment.LanguageCode } : {}),
        AccessToken: callMetadata.accessToken,
        IdToken: callMetadata.idToken,
        RefreshToken: callMetadata.refreshToken,
    };

    const putParams = {
        StreamName: kdsStreamName,
        PartitionKey: callMetadata.callId,
        Data: Buffer.from(JSON.stringify(kdsObject)),
    };

    try {
        await kinesisClient.send(new PutRecordCommand(putParams));
        // After the write, not before: a segment that did not reach Kinesis has
        // not been transcribed as far as anything downstream is concerned, and
        // counting it here would mark the meeting as having produced a
        // transcript and so suppress the metric that reports it did not. Both
        // engines write through this function, so this is the only place the
        // first segment of a meeting has to be recognised.
        noteTranscriptSegment(callMetadata);
        server.log.debug(
            `[${kdsObject.EventType}]: [${callMetadata.callId}] - Written ${
                kdsObject.EventType
            } event to KDS: ${stringifyCallMetaData(kdsObject)}`
        );
    } catch (error) {
        server.log.error(
            `[${kdsObject.EventType}]: [${
                callMetadata.callId
            }] - Error writing ${
                kdsObject.EventType
            } to KDS : ${normalizeErrorForLogging(
                error
            )} KDS object: ${stringifyCallMetaData(kdsObject)}`
        );
    }
};

function processTranscriptionResults(
    speakerName: string,
    result: Result,
    callMetadata: CallMetaData,
    server: FastifyInstance,
    timeOffsetSeconds = 0,
    diarization?: DiarizationSettings
): Record<string, Segment> {
    const channelId = result.ChannelId ?? CHANNEL_SYSTEM;
    if (diarizationEnabledFor(channelId, diarization)) {
        return buildDiarizedSegments(
            speakerName,
            result,
            channelId,
            callMetadata,
            server,
            timeOffsetSeconds
        );
    }

    const segments: Record<string, Segment> = {};

    // Initialize channel data if it doesn't exist
    if (!callMetadata.channels) {
        callMetadata.channels = {};
    }
    if (!callMetadata.channels[channelId]) {
        callMetadata.channels[channelId] = {
            currentSpeakerName: null,
            speakers: [],
            startTimes: [],
        };
    }

    const channelData = callMetadata.channels[channelId];

    if (channelData.currentSpeakerName !== speakerName) {
        channelData.currentSpeakerName = speakerName;
        channelData.speakers.push(speakerName);
        const lastItem = result.Alternatives?.[0]?.Items?.[result.Alternatives[0].Items.length - 1];
        if (lastItem) {
            // Store absolute (offset-adjusted) start time so segment ids and
            // ordering stay monotonic across reconnects (see startTranscribe).
            channelData.startTimes.push((lastItem.StartTime ?? 0) + timeOffsetSeconds);
        }
    }

    const alternative = result.Alternatives?.[0];
    if (alternative?.Items) {
        for (const item of alternative.Items) {
            addItemToSegment(item, segments, channelData, channelId, timeOffsetSeconds);
            if (DEBUG) {
                server.log.debug(`[${callMetadata.callId}] Item ${item.StartTime}, ${item.EndTime}, ${item.Content}`);
                server.log.debug(`[${callMetadata.callId}] Speakers ${JSON.stringify(channelData.speakers)}`);
                server.log.debug(`[${callMetadata.callId}] Starttimes ${JSON.stringify(channelData.startTimes)}`);
                server.log.debug(`[${callMetadata.callId}] Segments ${JSON.stringify(segments)}`);
            }
        }
    }
  
    if (!result.IsPartial) {
        server.log.debug(`[${callMetadata.callId}] Non partial result - Resetting channel speaker data for ${channelId}`);
        channelData.currentSpeakerName = null;
        channelData.speakers = [];
        channelData.startTimes = [];
    }
  
    return segments;
}
  
/**
 * Bin an item into a segment keyed by the CLIENT-reported speaker (activeSpeaker /
 * agentId). Used only when diarization is off for the channel — a diarized
 * channel is segmented by Transcribe's own speaker turns instead, in
 * buildDiarizedSegments.
 */
function addItemToSegment(
    item: Item,
    segments: Record<string, Segment>,
    channelData: ChannelSpeakerData,
    channelId: string,
    timeOffsetSeconds = 0
): void {
    const { speakers, startTimes } = channelData;
    // startTimes are already absolute (offset-adjusted); compare against the
    // item's absolute start time so the speaker lookup stays correct.
    const itemStart = (item.StartTime ?? 0) + timeOffsetSeconds;
    const itemEnd = (item.EndTime ?? 0) + timeOffsetSeconds;
    let index = startTimes.findIndex((time) => time > itemStart);
    if (index == -1) {
        // -1 means item.Starttime is greater than all speaker startimes, so use the last speaker
        index = startTimes.length - 1;
    } else if (index > 0) {
        // choose prior speaker starttime, unless we're already at the start of the list
        index = index - 1;
    }
    const segmentId = `${speakers[index] ?? 'unknown'}-${startTimes[index] ?? 'unknown'}-${channelId}`;

    if (!segments[segmentId]) {
        segments[segmentId] = {
            SegmentId: segmentId,
            Speaker: speakers[index] ?? 'unknown',
            StartTime: startTimes[index] ?? 0,
            EndTime: itemEnd,
            Transcript: '',
        };
    } else if (item.Type === 'pronunciation') {
        segments[segmentId].Transcript += ' ';
    }

    segments[segmentId].EndTime = itemEnd;
    segments[segmentId].Transcript += item.Content;
}

// Returns the highest absolute segment EndTime (seconds) written by this call,
// which the caller logs when it reconnects. Returns timeOffsetSeconds unchanged
// when nothing was written.
export const writeTranscriptionSegment = async function (
    transcribeMessageJson: TranscriptEvent,
    callMetadata: CallMetaData,
    server: FastifyInstance,
    timeOffsetSeconds = 0,
    diarization?: DiarizationSettings
): Promise<number> {
    let maxEndTime = timeOffsetSeconds;
    if (
        transcribeMessageJson.Transcript?.Results &&
    transcribeMessageJson.Transcript?.Results.length > 0
    ) {
        const result = transcribeMessageJson.Transcript.Results[0];
        if (result.Alternatives && result.Alternatives.length > 0) {
            const speakerName =
                result.ChannelId === CHANNEL_SYSTEM
                    ? callMetadata.activeSpeaker
                    : callMetadata?.agentId ?? 'n/a';
            const languageCode = resultLanguageCode(result);
            const segments = processTranscriptionResults(
                speakerName,
                result,
                callMetadata,
                server,
                timeOffsetSeconds,
                diarization
            );

            for (const segment of Object.values(segments)) {
                if (segment.EndTime > maxEndTime) {
                    maxEndTime = segment.EndTime;
                }
                await writeSegmentToKds(
                    {
                        SegmentId: segment.SegmentId,
                        Channel: transcriptChannelFor(result.ChannelId),
                        StartTime: segment.StartTime,
                        EndTime: segment.EndTime,
                        Transcript: segment.Transcript,
                        // Per-segment: a diarized channel can settle an early
                        // window while Transcribe still calls the result partial.
                        IsPartial: segment.IsPartial ?? result.IsPartial ?? false,
                        // Already carries any `(spk_N)` suffix — see
                        // buildDiarizedSegments.
                        Speaker: segment.Speaker,
                        // Every segment of a result is in the result's language.
                        LanguageCode: languageCode,
                    },
                    callMetadata,
                    server
                );

            }
        }
    }
    return maxEndTime;
};
