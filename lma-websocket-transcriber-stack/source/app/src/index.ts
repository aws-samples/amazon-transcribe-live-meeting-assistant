/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import fastify from 'fastify';
import websocket from '@fastify/websocket';
import { FastifyRequest } from 'fastify';

import WebSocket from 'ws'; // type structure for the websocket object used by fastify/websocket
// import stream from 'stream';
import os from 'os';
import path from 'path';
import { S3Client, PutObjectCommand } from '@aws-sdk/client-s3';
import BlockStream from 'block-stream2';

import fs from 'fs';
import { randomUUID } from 'crypto';

import {
    startTranscribe,
    writeCallStartEvent,
    writeCallEndEvent,
    CallMetaData,
    SocketCallData,
    writeCallRecordingEvent,
    resolveAsrEngine,
    startMicrovmAsr,
    pushAsrAudio,
    stopMicrovmAsr,
    ASR_FINISH_GRACE_MS,
    shouldFallbackToTranscribe,
    getAsrRuntimeConfig,
    diarizationSettingsFor,
    writeCaptureContextEvent,
} from './calleventdata';
import {
    CaptureContext,
    captureSourceFor,
    transcriptionContextFor,
    transcriptionEngineName,
} from './calleventdata/capture-context';
import type { AsrEngineName } from './calleventdata/asr-microvm';

import {
    createWavHeader,
    posixifyFilename,
    normalizeErrorForLogging,
    resolveShouldRecordCall,
    describeRequest,
    stringifyCallMetaData,
    redactTokenLike,
} from './utils';
import { buildLoggerOptions } from './utils/logger-options';
import { recordingLink, s3RecordingStore, uploadRecording } from './utils/recording-upload';
import { SessionLifecycle, parseReconnectGraceMs, recordedAudioSeconds } from './calleventdata/session-lifecycle';
import { pageSpeakersFor } from './calleventdata/speaker-fusion';
import { bindLogContext, runWithLogContext, LogContext } from './utils/log-context';

import {
    authorizationOf,
    checkBearer,
    clientConfigurationWarning,
    getAuthenticatedCaller,
} from './utils/jwt-verifier';
import {
    CAPABILITIES_PATH,
    WEBSOCKET_PLUGIN_OPTIONS,
    sendCapabilities,
    tokensFromProtocols,
} from './utils/token-protocol';
import { HEALTH_CHECK_PATH, registerRequestAuthentication, trustProxy } from './utils/request-auth';
import {
    VerifiedStartCaller,
    refuseUnverifiedStart,
    verifyStartIdentity,
    withVerifiedOwner,
} from './calleventdata/start-identity';

import {
    noteStreamingSessionStarted,
    noteStreamingSessionEnded,
    noteStreamingStartNotChecked,
    noteScreenVideoWithheld,
} from './metrics/session';
import { RECORD_SCREEN_VIDEO_DEFAULT, getSessionSettings } from './calleventdata/session-settings';
import { startTranscriptionEngine } from './calleventdata/engine-start';
import {
    applySpeakerFieldAliases,
    DEFAULT_REMOTE_SPEAKER_NAME,
    DEFAULT_SYSTEM_LABEL,
} from './calleventdata/speaker-fields';

import {
    VideoSession,
    startVideoSession,
    endVideoSession,
    videoSocketDropped,
    writeVideoChunk,
    notifyAudioRecordingDone,
    awaitPendingMuxes,
    getVideoSession,
    videoRecordingEnabled,
    isStoredVideoSession,
} from './videorecording';
import {
    PendingVideoChunks,
    VIDEO_NOT_ENABLED_CLOSE,
    routeBinaryFrame,
    keyframeSourceFor,
    videoAdmission,
    videoAllowed,
    videoStartedFrame,
} from './video-admission';

import { CONSENT_REQUEST_TIMEOUT_MS, ConsentApi } from './consent/appsync';
import { createLmaApiCaller, lmaApiUrl } from './lma-api';
import {
    RETENTION_PLACEHOLDER,
    decideAtStart,
    noticeTemplateOf,
    parseClientConsent,
    settingsFrame,
} from './consent/rules';
import { ConsentSession } from './consent/session';
import { PendingConsentFrames } from './consent/pending-frames';
import { readConsentSettings } from './consent/settings';
import {
    MeetingAccess,
    decideMeetingAccess,
    mayResumeWhenRefused,
    meetingRefusal,
    recordingBaseName,
    readMeetingRecordWithRetries,
    withStorageNameClaim,
    MEETING_READ_ATTEMPT_TIMEOUT_MS,
} from './calleventdata/meeting-session';
import { claimStorageName, dynamoDbConditionalPut } from './calleventdata/storage-name';

const AWS_REGION = process.env['AWS_REGION'] || 'us-east-1';
const RECORDINGS_BUCKET_NAME =
    process.env['RECORDINGS_BUCKET_NAME'] || undefined;
// RECORDINGS_KEY_PREFIX is what the CFN task definition sets (AudioFilePrefix
// parameter); RECORDING_FILE_PREFIX kept for backward compatibility with any
// standalone deployments that set the old (previously ignored) name.
const RECORDING_FILE_PREFIX =
    process.env['RECORDINGS_KEY_PREFIX'] ||
    process.env['RECORDING_FILE_PREFIX'] ||
    'lma-audio-recordings/';
const CPU_HEALTH_THRESHOLD = parseInt(
    process.env['CPU_HEALTH_THRESHOLD'] || '50',
    10
);
const LOCAL_TEMP_DIR = process.env['LOCAL_TEMP_DIR'] || '/tmp/';
const WS_LOG_LEVEL = (process.env['WS_LOG_LEVEL'] || 'info').toLowerCase();
const LOG_FORMAT = process.env['LOG_FORMAT'] || 'json';
const WS_LOG_INTERVAL = parseInt(process.env['WS_LOG_INTERVAL'] || '120', 10);
// How long a meeting whose audio connection closed without an END waits for its
// client to reconnect and continue it (see calleventdata/detached-sessions.ts).
// 0 ends the meeting as soon as the connection closes; a value that is not a
// number leaves the default.
const AUDIO_RECONNECT_GRACE_MS = parseReconnectGraceMs(process.env['AUDIO_RECONNECT_GRACE_MS']);
// How the server closes a connection whose meeting's consent stops its capture.
const CONSENT_CLOSE = { code: 1008, reason: 'meeting consent does not allow capture' };
// Whether a meeting is recorded when its client says nothing is the Meeting
// Recording section's setting, read per meeting with this task's
// SHOULD_RECORD_CALL as the fallback: see calleventdata/session-settings.ts.

const s3Client = new S3Client({ region: AWS_REGION });

// Meeting consent (docs/meeting-consent.md). A client's consent step is recorded
// on the meeting through the LMA API with this task's role (lma-api.ts: AppSync
// at GRAPHQL_ENDPOINT unless LMA_API_TRANSPORT says otherwise); without the
// endpoint no consent can be recorded, so an opt-in meeting is not captured.
const LMA_API_URL = ((): string => {
    try {
        return lmaApiUrl();
    } catch (error) {
        console.error(`[LMA API]: not used: ${error instanceof Error ? error.message : String(error)}`);
        return '';
    }
})();
const CONSENT_EVIDENCE_PREFIX = process.env['CONSENT_EVIDENCE_PREFIX'] || 'lma-consent-evidence/';
// A URL the client cannot use (not https, or an unknown LMA_API_TRANSPORT) is
// reported once and treated as no API, rather than stopping the server.
const apiCaller = (timeoutMs: number): ReturnType<typeof createLmaApiCaller> | undefined => {
    if (!LMA_API_URL) {
        return undefined;
    }
    try {
        return createLmaApiCaller({ region: AWS_REGION, timeoutMs });
    } catch (error) {
        console.error(`[LMA API]: not used: ${error instanceof Error ? error.message : String(error)}`);
        return undefined;
    }
};
const graphqlCaller = apiCaller(CONSENT_REQUEST_TIMEOUT_MS);
const consentApi = graphqlCaller ? new ConsentApi(graphqlCaller) : undefined;
// The meeting-record read at START holds the client's audio, so its requests
// are abandoned after a few seconds rather than the consent calls' timeout.
const meetingRecordCaller = apiCaller(MEETING_READ_ATTEMPT_TIMEOUT_MS);

// The file name a new meeting's stored files are named with is claimed for it
// in the meeting table at START (calleventdata/storage-name.ts).
const storageNamePut = dynamoDbConditionalPut();

/** A JSON frame to the client. Clients that predate these frames ignore them. */
const sendFrame = (ws: WebSocket, frame: Record<string, unknown>): void => {
    if (ws.readyState !== WebSocket.OPEN) {
        return;
    }
    try {
        ws.send(JSON.stringify(frame));
    } catch (error) {
        server.log.error(`[CONSENT]: could not send a frame to the client: ${normalizeErrorForLogging(error)}`);
    }
};

/** Consent frames that arrived while their connection's START was still being handled. */
const pendingConsentFrames = new PendingConsentFrames<WebSocket>();

const putConsentEvidence = async (key: string, bytes: Buffer, contentType: string): Promise<void> => {
    await s3Client.send(
        new PutObjectCommand({ Bucket: RECORDINGS_BUCKET_NAME, Key: key, Body: bytes, ContentType: contentType })
    );
};

// Which connection carries which meeting, and how each meeting's session ends
// (calleventdata/session-lifecycle.ts).
const sessions = new SessionLifecycle<WebSocket>({
    graceMs: AUDIO_RECONNECT_GRACE_MS,
    log: {
        info: (message) => server.log.info(message),
        warn: (message) => server.log.warn(message),
        error: (message) => server.log.error(message),
        debug: (message) => server.log.debug(message),
    },
    isShuttingDown: () => shuttingDown,
    writeCallEndEvent: (callMetaData) => writeCallEndEvent(callMetaData, server),
    finishRecording: (socketData, callMetaData) => finishRecording(socketData, callMetaData),
    // A task that is shutting down has a stop timeout to keep within, so it
    // gives each session only the usual grace for its last rows.
    stopEngine: (socketData) =>
        stopMicrovmAsr(socketData, server, shuttingDown ? { finishWaitMs: ASR_FINISH_GRACE_MS } : {}),
    startTranscription: async (socketData) => {
        noteStreamingSessionStarted(socketData.callMetadata);
        await startTranscription(socketData, server);
    },
    writeAudio: (socketData, frame) => writeSessionAudio(socketData, frame),
    noteSessionEnded: noteStreamingSessionEnded,
    describe: stringifyCallMetaData,
    describeError: normalizeErrorForLogging,
});
const recordingStore = s3RecordingStore(s3Client, RECORDINGS_BUCKET_NAME, {
    info: (message) => server.log.info(message),
    warn: (message) => server.log.warn(message),
    error: (message) => server.log.error(message),
});
// Sockets dedicated to a video stream (announced by START_VIDEO). Binary
// frames on these sockets are fragmented-MP4 chunks, not audio PCM.
const videoSocketMap = new Map<WebSocket, VideoSession>();
// Chunks that arrive while their connection's START_VIDEO is still being handled.
const pendingVideoChunks = new PendingVideoChunks<WebSocket>();

/**
 * The live audio session for a callId, if any. Used to authorize START_VIDEO:
 * a video stream may only join a call that is currently streaming audio, and
 * only for the user who started it.
 *
 * Linear scan over the connected sessions — one per concurrent call on this
 * task, so a handful to low hundreds, and this runs once per video stream (not
 * per frame).
 */
const findAudioSessionByCallId = (callId: string): SocketCallData | undefined => sessions.findLive(callId);

/**
 * Close the video connections of a meeting's capture session whose video has
 * been ended on the server (its consent stopped capture), so their client stops
 * sending rather than streaming into a finished recording. Unbound first, so
 * their close is not taken for a drop to wait for a reconnect from.
 */
const closeVideoConnections = (
    callId: string,
    sessionNumber: number | undefined,
    close: { code: number, reason: string }
): void => {
    for (const [videoWs, video] of [...videoSocketMap]) {
        if (video.callId === callId && (video.sessionNumber ?? 1) === (sessionNumber ?? 1)) {
            videoSocketMap.delete(videoWs);
            try {
                videoWs.close(close.code, close.reason);
            } catch {
                // already closed
            }
        }
    }
};

// create fastify server (with logging enabled for non-PROD environments)
const server = fastify({
    logger: buildLoggerOptions({ level: WS_LOG_LEVEL, format: LOG_FORMAT }),
    disableRequestLogging: true,
    // request.ip is the viewer's address that CloudFront forwarded, not the
    // load balancer's: see TRUSTED_PROXY_HOPS in utils/request-auth.ts.
    trustProxy,
});
// register the @fastify/websocket plugin with the fastify server; it answers a
// client that offers its tokens as subprotocols with one that carries none
// (utils/token-protocol.ts).
server.register(websocket, WEBSOCKET_PLUGIN_OPTIONS);

// Every request except the load balancer's health check is limited per client
// address, and every one except the health check and CORS preflights is
// authenticated, before it is routed (utils/request-auth.ts).
registerRequestAuthentication(server);

// Setup Route for websocket connection.
//
// The `websocket: true` route MUST be registered only after the
// `@fastify/websocket` plugin has finished loading — otherwise the plugin's
// onRoute hook (which installs the HTTP-upgrade interception) isn't wired yet,
// so upgrade requests fall through to the normal HTTP handler and the handler
// is invoked with (request, reply) instead of (socket, request). That yields
// `ws.on is not a function` -> HTTP 500 on every WS connect. Under Fastify 3 /
// @fastify/websocket 5 the unawaited `server.register(websocket)` above
// happened to order correctly; under Fastify 5 / @fastify/websocket 11 it does
// not. `server.after()` guarantees the plugin is loaded before we add the route
// (no top-level await needed in this module).
server.after(() => {
    server.get(
        '/api/v1/ws',
        { websocket: true, logLevel: 'debug' },
        (socket, request) => {
            // This connection's log context: every record written while one of
            // its handlers runs carries the session id, and the call id once
            // the START frame names it.
            const logContext = { sessionId: randomUUID() };
            runWithLogContext(logContext, () => {
                // The address the server resolved through trustProxy, the one
                // the request rate limit counts.
                const clientIP = request.ip;
                server.log.debug(
                    `[NEW CONNECTION]: [${clientIP}] - Received new connection request @ /api/v1/ws. ${describeRequest(
                        request
                    )}`
                );

                registerHandlers(clientIP, socket, request, logContext); // setup the handler functions for websocket events
            });
        }
    );
});

// What this transcriber supports, read without a token by the clients that may
// meet an older transcriber before they decide how to send their tokens
// (utils/token-protocol.ts).
server.get(CAPABILITIES_PATH, { logLevel: 'warn' }, (_request, reply) => sendCapabilities(reply));

type HealthCheckRemoteInfo = {
    addr: string;
    tsFirst: number;
    tsLast: number;
    count: number;
};
const healthCheckStats = new Map<string, HealthCheckRemoteInfo>();

// Setup Route for health check
server.get(HEALTH_CHECK_PATH, { logLevel: 'warn' }, (request, response) => {
    const now = Date.now();
    const cpuUsage = (os.loadavg()[0] / os.cpus().length) * 100;
    const isHealthy = cpuUsage > CPU_HEALTH_THRESHOLD ? false : true;
    const status = isHealthy ? 200 : 503;

    const remoteIp = request.socket.remoteAddress || 'unknown';
    const item = healthCheckStats.get(remoteIp);
    if (!item) {
        server.log.debug(
            `[HEALTH CHECK]: [${remoteIp}] - Received First health check from load balancer. ${describeRequest(
                request
            )} ==> Health Check status - CPU Usage%: ${cpuUsage}, IsHealthy: ${isHealthy}, Status: ${status}`
        );
        healthCheckStats.set(remoteIp, {
            addr: remoteIp,
            tsFirst: now,
            tsLast: now,
            count: 1,
        });
    } else {
        item.tsLast = now;
        ++item.count;
        const elapsed_seconds = Math.round((item.tsLast - item.tsFirst) / 1000);
        if (elapsed_seconds % WS_LOG_INTERVAL == 0) {
            server.log.debug(
                `[HEALTH CHECK]: [${remoteIp}] - Received Health check # ${
                    item.count
                } from load balancer. ${describeRequest(
                    request
                )} ==> Health Check status - CPU Usage%: ${cpuUsage}, IsHealthy: ${isHealthy}, Status: ${status}`
            );
        }
    }

    response
        .code(status)
        .header(
            'Cache-Control',
            'max-age=0, no-cache, no-store, must-revalidate, proxy-revalidate'
        )
        .send({ 'Http-Status': status, Healthy: isHealthy });
});

// Setup handlers for websocket events - 'message', 'close', 'error'
const registerHandlers = (
    clientIP: string,
    ws: WebSocket,
    request: FastifyRequest,
    logContext: LogContext
): void => {
    // A listener runs in the context of whatever emitted the event, not of the
    // code that registered it, so each one enters the connection's context.
    ws.on('message', (data, isBinary) => runWithLogContext(logContext, () => onWsMessage(data, isBinary)));
    ws.on('close', (code: number) => runWithLogContext(logContext, () => onWsCloseEvent(code)));
    ws.on('error', (error: Error) => runWithLogContext(logContext, () => onWsErrorEvent(error)));

    async function onWsMessage(data: WebSocket.RawData, isBinary: boolean): Promise<void> {
        try {
            if (isBinary) {
                const audioinput = Buffer.from(data as Uint8Array);
                await onBinaryMessage(clientIP, ws, audioinput);
            } else {
                await onTextMessage(
                    clientIP,
                    ws,
                    Buffer.from(data as Uint8Array).toString('utf8'),
                    request
                );
            }
        } catch (error) {
            // Close THIS socket; do not exit. This task multiplexes many
            // concurrent calls, so terminating the process because one client
            // sent a malformed frame (or one recording hit an I/O error) would
            // drop every other meeting in progress too.
            server.log.error(
                `[ON MESSAGE]: [${clientIP}] - Error processing message; closing this connection: ${normalizeErrorForLogging(
                    error
                )}`
            );
            // A START that failed part-way registered nothing: its held consent
            // frames and audio are not waiting for anything any more.
            pendingConsentFrames.drop(ws);
            sessions.dropAudio(ws);
            // A START that failed after registering a session on a connection
            // that had already closed: no close event is coming to hold or end it.
            try {
                await sessions.afterStart(ws);
            } catch (settleErr) {
                server.log.error(
                    `[ON MESSAGE]: [${clientIP}] - Error ending the session of a closed connection: ${normalizeErrorForLogging(settleErr)}`
                );
            }
            try {
                ws.close(1011, 'internal error processing message');
            } catch (closeErr) {
                server.log.error(
                    `[ON MESSAGE]: [${clientIP}] - Error closing connection: ${normalizeErrorForLogging(closeErr)}`
                );
            }
        }
    }

    function onWsCloseEvent(code: number): void {
        server.log.debug(
            `[ON WSCLOSE]: [${clientIP}] Received Websocket close message from the client. Closing the connection.`
        );

        try {
            onWsClose(ws, code);
        } catch (err) {
            server.log.error(
                `[ON WSCLOSE]: [${clientIP}] Error in WS close handler: ${normalizeErrorForLogging(
                    err
                )}`
            );
        }
    }

    function onWsErrorEvent(error: Error): void {
        server.log.error(
            `[ON WSERROR]: [${clientIP}] - Websocket error, forcing close: ${normalizeErrorForLogging(
                error
            )}`
        );
        // The close that follows drops them too; dropped here as well, so no
        // chunk held for this connection outlives the error.
        pendingVideoChunks.drop(ws);
        ws.close();
    }
};

const onBinaryMessage = async (
    clientIP: string,
    ws: WebSocket,
    data: Uint8Array
): Promise<void> => {
    // Video sockets carry fragmented-MP4 chunks, never audio PCM. Chunks
    // behind a START_VIDEO still being handled are written once it has a
    // session (video-admission.ts routeBinaryFrame).
    const videoSession = videoSocketMap.get(ws);
    const route = routeBinaryFrame(ws, data, videoSession !== undefined, pendingVideoChunks);
    if (route === 'video' && videoSession !== undefined) {
        writeVideoChunk(videoSession, data, server);
        return;
    }
    if (route === 'held') {
        return;
    }
    if (route === 'dropped') {
        server.log.error(
            `[ON BINARY MESSAGE]: [${clientIP}] - Too much video arrived before its START_VIDEO was handled; dropping a chunk.`
        );
        return;
    }

    // Held while the connection's START is handled, otherwise written to its
    // session (writeSessionAudio).
    if (!sessions.onAudio(ws, data)) {
        server.log.error(
            `[ON BINARY MESSAGE]: [${clientIP}] - Error: received audio data before metadata. Check logs for errors in START event.`
        );
    }
};

/** One frame of a session's audio: to its recording and its transcription engine. */
const writeSessionAudio = (socketData: SocketCallData, data: Uint8Array): void => {
    // Audio a meeting's consent does not allow is neither transcribed nor
    // recorded: an opt-in meeting before its consent is recorded, and any
    // meeting after an objection.
    if (socketData.consent && !socketData.consent.gateOpen) {
        return;
    }
    // Nor is audio that arrives after the meeting ended: its recording is being
    // finished, and its audio stream may be ending with the audio held for an
    // engine that was still starting.
    if (socketData.ended) {
        return;
    }

    if (
        socketData.audioInputStream !== undefined &&
        socketData.writeRecordingStream !== undefined &&
        socketData.recordingFileSize !== undefined
    ) {
        socketData.audioInputStream.write(data);
        socketData.writeRecordingStream.write(data);
        socketData.recordingFileSize += data.length;
        pushAsrAudio(socketData, data, server);
    } else {
        server.log.error(
            `[ON BINARY MESSAGE]: [${socketData.callMetadata.callId}] - Error: the session has no audio streams; dropping audio.`
        );
    }
};

/** Whether a START has been seen without the meeting record API (logged once). */
let warnedNoMeetingApi = false;

/**
 * What a START may do with the meeting it names (calleventdata/meeting-session.ts):
 * create it, add to it as its owner or an Admin, continue it in the session
 * reopenMeeting allowed, or nothing. A record that cannot be read after the
 * retries refuses the START, since it cannot be checked. `caller` is the START's
 * verified caller (calleventdata/start-identity.ts).
 */
const checkMeetingAccess = async (
    clientIP: string,
    callMetaData: CallMetaData,
    caller: VerifiedStartCaller
): Promise<MeetingAccess> => {
    if (!graphqlCaller) {
        // No LMA API (GRAPHQL_ENDPOINT, or LMA_API_URL), so no meeting record to read: the
        // START is taken as it comes, and no meeting can be continued.
        if (!warnedNoMeetingApi) {
            warnedNoMeetingApi = true;
            server.log.warn(
                '[START]: No LMA API endpoint: meeting records are not read at START, ' +
                    'and meetings cannot be continued.'
            );
        }
        return callMetaData.sessionNumber === undefined || callMetaData.sessionNumber === null
            ? { kind: 'append', offsetSeconds: 0 }
            : meetingRefusal('SESSION_NOT_ALLOWED');
    }
    try {
        const record = await readMeetingRecordWithRetries(
            meetingRecordCaller ?? graphqlCaller,
            callMetaData.callId
        );
        const access = decideMeetingAccess(record, caller, callMetaData.sessionNumber);
        const put = storageNamePut;
        return await withStorageNameClaim(
            access,
            put ? () => claimStorageName(callMetaData.callId, put) : undefined,
            (error) =>
                server.log.error(
                    `[START]: [${clientIP}][${callMetaData.callId}] - Could not claim the meeting's file name: ${normalizeErrorForLogging(error)}`
                )
        );
    } catch (error) {
        server.log.error(
            `[START]: [${clientIP}][${callMetaData.callId}] - Could not read the meeting record: ${normalizeErrorForLogging(error)}`
        );
        return meetingRefusal('MEETING_NOT_CHECKED');
    }
};

/**
 * Start transcription for a call with the engine it asked for.
 *
 * The MicroVM ASR engine has to acquire a MicroVM before it can transcribe
 * anything, so a failure there (quota, region, image still building) falls back
 * to Amazon Transcribe rather than losing the meeting's transcript. Audio that
 * arrives during the acquisition is buffered by both engines, and is
 * transcribed even if the meeting ends first (calleventdata/engine-start.ts).
 */
const startTranscription = (socketData: SocketCallData, server_: typeof server): Promise<void> =>
    startTranscriptionEngine(socketData, {
        chooseEngine: async (data) => {
            // Runtime config decides the deployment default, so the engine can be switched
            // from the Transcription Engine section of the Configuration page without redeploying the task.
            const runtime = await getAsrRuntimeConfig(server_);
            // The meeting's Amazon Transcribe options, resolved once at its start: one
            // that only Amazon Transcribe offers keeps the meeting on it.
            const { transcription } = data.sessionSettings ?? (await getSessionSettings(server_.log));
            return resolveAsrEngine(data.callMetadata, server_, runtime, transcription);
        },
        startMicrovm: (data) => startMicrovmAsr(data, server_),
        startTranscribe: (data, options) => startTranscribe(data, server_, options),
        fallbackToTranscribe: shouldFallbackToTranscribe,
        noteEngine: (data, engine) => noteTranscriptionEngine(data, engine, server_),
        log: server_.log,
    });

/**
 * The meeting's transcription fields (capture-context.ts), from its engine and
 * the settings it started with.
 */
const transcriptionContextOf = (socketData: SocketCallData, engine: AsrEngineName) => {
    const transcription = socketData.sessionSettings?.transcription;
    return transcriptionContextFor(
        engine,
        diarizationSettingsFor(socketData.callMetadata, transcription?.showSpeakerLabel ?? false),
        transcription
    );
};

/**
 * The engine now transcribing the meeting. When its record names another one --
 * the MicroVM could not start and Amazon Transcribe took over, or the setting
 * changed while an opt-in meeting waited for consent -- the record's
 * transcription fields are written again. In the background: transcription
 * does not wait on it, and a lost event is logged by writeCallEvent.
 */
const noteTranscriptionEngine = (
    socketData: SocketCallData,
    engine: AsrEngineName,
    server_: typeof server
): void => {
    if (socketData.recordedTranscriptionEngine === transcriptionEngineName(engine)) {
        return;
    }
    const context = transcriptionContextOf(socketData, engine);
    socketData.recordedTranscriptionEngine = context.TranscriptionEngine;
    void writeCaptureContextEvent(socketData.callMetadata, context, server_);
};

const onTextMessage = async (
    clientIP: string,
    ws: WebSocket,
    data: string,
    request: FastifyRequest
): Promise<void> => {
    type queryobj = {
        authorization: string;
        id_token: string;
        refresh_token: string;
    };

    type headersobj = {
        authorization: string;
        id_token: string;
        refresh_token: string;
    };

    const query = request.query as queryobj;
    const headers = request.headers as headersobj;
    const auth = authorizationOf(request);
    const protocolTokens = tokensFromProtocols(request.headers['sec-websocket-protocol']);
    const idToken = query.id_token || headers.id_token || protocolTokens.id;
    const refreshToken = query.refresh_token || headers.refresh_token || protocolTokens.refresh;

    const match = auth?.match(/^Bearer (.+)$/);
    let callMetaData: CallMetaData;
    try {
        callMetaData = applySpeakerFieldAliases(JSON.parse(data) as CallMetaData);
    } catch (parseErr) {
        // A truncated/garbled control frame is the client's problem, not grounds
        // for tearing down every other call on this task. The serialized error can
        // quote a fragment of the frame it failed on, so it goes through
        // redactTokenLike() for the same reason the verifier errors do.
        server.log.error(
            `[ON TEXT MESSAGE]: [${clientIP}] - Ignoring unparseable control frame: ${redactTokenLike(
                normalizeErrorForLogging(parseErr)
            )}`
        );
        return;
    }
    // Synchronously, before this handler's first await: the socket hands each
    // frame to its handler as it arrives without waiting for the previous one,
    // so consent frames and audio sent right behind a START are held from here
    // until the START has registered its meeting on the connection.
    if (callMetaData.callEvent === 'START') {
        pendingConsentFrames.begin(ws);
        sessions.holdAudio(ws, callMetaData.samplingRate);
    }
    // ...and the video chunks a client sends right behind START_VIDEO, the
    // initialization segment first, until the connection has its video session.
    if (callMetaData.callEvent === 'START_VIDEO') {
        pendingVideoChunks.begin(ws);
    }
    if (!match) {
        server.log.error(
            `[AUTH]: [${clientIP}] - No Bearer token found in header or query string. ${describeRequest(
                request,
                { describeBriefly: true }
            )}`
        );
        pendingConsentFrames.drop(ws);
        sessions.dropAudio(ws);
        pendingVideoChunks.drop(ws);
        return;
    }

    const accessToken = match[1];

    // Consent frames are answered before the generic log line below: an
    // evidence frame carries an image, which does not belong in the log.
    if (await onConsentFrame(clientIP, ws, callMetaData as unknown as Record<string, unknown>)) {
        return;
    }

    // The parsed frame is logged rather than the raw `data` string: a client may
    // put token fields in the control frame as well as in the query string, and
    // stringifyCallMetaData drops those while keeping the rest of the metadata.
    server.log.debug(
        `[ON TEXT MESSAGE]: [${clientIP}][${
            callMetaData.callId
        }] - Call Metadata received from client: ${stringifyCallMetaData(callMetaData)}`
    );

    callMetaData.accessToken = accessToken;
    callMetaData.idToken = idToken;
    callMetaData.refreshToken = refreshToken;

    if (callMetaData.callEvent === 'START') {
        // generate random metadata if none is provided
        callMetaData.callId = callMetaData.callId || randomUUID();
        bindLogContext({ callId: callMetaData.callId });

        // The START's token is verified again and must name the user the
        // connection was upgraded for. That user owns what the START creates;
        // nothing in the frame does (calleventdata/start-identity.ts).
        const identity = await verifyStartIdentity(auth, getAuthenticatedCaller(request), (value) =>
            checkBearer(value)
        );
        if (!identity.ok) {
            server.log.warn(
                `[START]: [${clientIP}][${callMetaData.callId}] - Not capturing this meeting (${identity.refusal.code}): ${identity.reason}`
            );
            pendingConsentFrames.drop(ws);
            sessions.dropAudio(ws);
            refuseUnverifiedStart(identity, callMetaData.callId, (frame) => sendFrame(ws, frame), ws);
            return;
        }
        const caller = identity.caller;
        withVerifiedOwner(callMetaData, caller);
        callMetaData.fromNumber = callMetaData.fromNumber || DEFAULT_REMOTE_SPEAKER_NAME;
        callMetaData.toNumber = callMetaData.toNumber || DEFAULT_SYSTEM_LABEL;
        callMetaData.activeSpeaker =
            callMetaData.activeSpeaker ?? callMetaData?.fromNumber ?? 'unknown';

        // Once per meeting: the engine paths below and every Transcribe
        // reconnect read these from the call rather than again. The engine
        // switch is read alongside, for the capture context START records.
        const [sessionSettings, asrRuntime] = await Promise.all([
            getSessionSettings(server.log),
            getAsrRuntimeConfig(server),
        ]);
        callMetaData.shouldRecordCall = resolveShouldRecordCall(
            callMetaData.shouldRecordCall,
            sessionSettings.recording.recordAudio
        );

        callMetaData.agentId = callMetaData.agentId || randomUUID();

        // Whether this meeting may be captured, from the Meeting Consent settings
        // and the client's consent step (docs/meeting-consent.md). A refused
        // meeting is not created at all.
        const clientConsent = parseClientConsent(callMetaData.consent);
        const consentDecision = decideAtStart(await readConsentSettings(server.log), clientConsent);
        if (consentDecision.kind === 'reject') {
            server.log.warn(
                `[CONSENT]: [${clientIP}][${callMetaData.callId}] - Not capturing this meeting (${consentDecision.code}): ${consentDecision.message}`
            );
            sendFrame(ws, {
                event: 'CONSENT_STATE',
                callId: callMetaData.callId,
                captureAllowed: false,
                code: consentDecision.code,
                message: consentDecision.message,
            });
            pendingConsentFrames.drop(ws);
            sessions.dropAudio(ws);
            ws.close(1008, 'meeting consent required');
            return;
        }
        // The same user reconnecting to a meeting whose connection dropped on
        // this task: carry on with that session rather than starting another.
        // Its old connection may not have been seen to close yet (a dropped
        // network is noticed by the client first), so a live session of the
        // same meeting and user is taken over the same way.
        const resumeHeldSession = async (): Promise<boolean> => {
            const resumed = await sessions.resume(
                ws,
                callMetaData.callId,
                caller.sub,
                callMetaData,
                async () => {
                    for (const frame of pendingConsentFrames.release(ws)) {
                        await onConsentFrame(clientIP, ws, frame);
                    }
                }
            );
            if (resumed) {
                await sessions.afterStart(ws);
            }
            return Boolean(resumed);
        };

        // A START that names an existing meeting adds to it, so it is accepted
        // from the meeting's owner or an Admin; one that continues a meeting
        // must name the session reopenMeeting allowed on it. Checked before
        // anything is written for the meeting (calleventdata/meeting-session.ts).
        // The session's number and offset come from the meeting record, never
        // from the client.
        const access = await checkMeetingAccess(clientIP, callMetaData, caller);
        if (access.kind === 'refuse') {
            // A record that could not be read does not end a session held on
            // this task: its reconnect resumes it, as it did before START read
            // the record.
            if (mayResumeWhenRefused(access) && (await resumeHeldSession())) {
                server.log.warn(
                    `[START]: [${clientIP}][${callMetaData.callId}] - The meeting record could not be read; resumed the session held for this caller.`
                );
                return;
            }
            if (access.code === 'MEETING_NOT_CHECKED') {
                noteStreamingStartNotChecked();
            }
            server.log.warn(
                `[START]: [${clientIP}][${callMetaData.callId}] - Not capturing this meeting (${access.code}).`
            );
            sendFrame(ws, {
                event: 'CONSENT_STATE',
                callId: callMetaData.callId,
                captureAllowed: false,
                code: access.code,
                message: access.message,
            });
            pendingConsentFrames.drop(ws);
            sessions.dropAudio(ws);
            ws.close(1008, 'meeting not available to this caller');
            return;
        }
        callMetaData.sessionNumber = access.sessionNumber;
        callMetaData.sessionOffsetSeconds = access.offsetSeconds;
        if (consentDecision.kind === 'capture' && consentDecision.warning) {
            server.log.warn(`[CONSENT]: [${clientIP}][${callMetaData.callId}] - ${consentDecision.warning}`);
            sendFrame(ws, {
                event: 'CONSENT_STATE',
                callId: callMetaData.callId,
                captureAllowed: true,
                code: 'CONSENT_NOT_RECORDED',
                message: 'This meeting is captured without a consent record.',
            });
        }

        if (await resumeHeldSession()) {
            return;
        }

        // How the meeting is captured and transcribed, stored on its record. The
        // engine is the one it is expected to start with; noteTranscriptionEngine
        // writes it again if another one transcribes it. No log here: the engine
        // is resolved again, with its warnings, when transcription starts.
        const captureContext: CaptureContext = {
            CaptureSource: captureSourceFor(callMetaData.clientType),
            ...transcriptionContextFor(
                resolveAsrEngine(callMetaData, undefined, asrRuntime, sessionSettings.transcription),
                diarizationSettingsFor(callMetaData, sessionSettings.transcription.showSpeakerLabel),
                sessionSettings.transcription
            ),
        };
        await writeCallStartEvent(callMetaData, server, captureContext);
        // Local files named per session (see SocketCallData.recordingTempPath);
        // the S3 key is the meeting's, from its callId (see finishRecording).
        const sessionFileTag = randomUUID().slice(0, 8);
        const recordingTempPath = localRecordingPath(callMetaData, sessionFileTag, 'raw');
        const recordingWavPath = localRecordingPath(callMetaData, sessionFileTag, 'wav');
        const writeRecordingStream = fs.createWriteStream(recordingTempPath);
        const recordingFileSize = 0;

        const highWaterMarkSize = (callMetaData.samplingRate / 10) * 2 * 2;
        const audioInputStream = new BlockStream({ size: highWaterMarkSize });
        const socketCallMap: SocketCallData = {
            sessionSettings,
            callMetadata: {
                callId: callMetaData.callId,
                callEvent: callMetaData.callEvent,
                fromNumber: callMetaData.fromNumber,
                toNumber: callMetaData.toNumber,
                activeSpeaker: callMetaData.activeSpeaker,
                agentId: callMetaData.agentId,
                accessToken: callMetaData.accessToken,
                idToken: callMetaData.idToken,
                refreshToken: callMetaData.refreshToken,
                shouldRecordCall: callMetaData.shouldRecordCall,
                samplingRate: callMetaData.samplingRate,
                channels: callMetaData.channels,
                asrEngine: callMetaData.asrEngine,
                maxSpeakers: callMetaData.maxSpeakers,
                // Per-channel diarization opt-in, honoured by both engines. This
                // object is a WHITELIST copy, so a field omitted here is silently
                // dropped and the feature would appear to do nothing.
                diarizeSystemChannel: callMetaData.diarizeSystemChannel,
                diarizeMicChannel: callMetaData.diarizeMicChannel,
                // The capture session and its place on the meeting's timeline,
                // as checked above against the meeting record.
                sessionNumber: callMetaData.sessionNumber,
                sessionOffsetSeconds: callMetaData.sessionOffsetSeconds,
            },
            audioInputStream: audioInputStream,
            writeRecordingStream: writeRecordingStream,
            recordingFileSize: recordingFileSize,
            recordingTempPath,
            recordingWavPath,
            startStreamTime: new Date(),
            speakerEvents: [],
            ended: false,
            // From the VERIFIED token, not the message body — this is what
            // later authorizes START_VIDEO for the same callId.
            ownerSub: caller.sub,
            recordedTranscriptionEngine: captureContext.TranscriptionEngine,
            captureSource: captureContext.CaptureSource,
        };
        // The consent session sends to connection.ws, which follows the
        // meeting to the connection its client reconnects with.
        const connection = sessions.register(ws, socketCallMap);
        if (consentDecision.kind === 'consent' && clientConsent) {
            socketCallMap.consent = new ConsentSession(callMetaData.callId, consentDecision, clientConsent, {
                api: consentApi,
                callerUsername: caller.username,
                callerIsAdmin: caller.groups.includes('Admin'),
                putEvidence: putConsentEvidence,
                evidencePrefix: CONSENT_EVIDENCE_PREFIX,
                send: (frame) => sendFrame(connection.ws, frame),
                onGate: (open, reason, discard) => onConsentGate(connection.ws, socketCallMap, open, reason, discard),
                log: server.log,
            });
        }
        void socketCallMap.consent?.begin();
        // Consent frames sent right behind this START, before transcription
        // starts: a held objection closes the gate before the engine is started.
        for (const frame of pendingConsentFrames.release(ws)) {
            await onConsentFrame(clientIP, ws, frame);
        }
        // Then the audio sent behind it, through the consent gate those frames
        // left, into the recording and the engine's buffer before the engine
        // starts; audio from here on goes straight to the session.
        sessions.releaseAudio(ws);
        // An opt-in meeting starts transcribing when its consent record allows
        // it (onConsentGate); every other meeting starts now.
        if (
            !socketCallMap.ended &&
            !socketCallMap.transcriptionStarted &&
            (!socketCallMap.consent || socketCallMap.consent.gateOpen)
        ) {
            socketCallMap.transcriptionStarted = true;
            // Before transcription starts, so the clock the time-to-first-segment
            // metric reads covers establishing the engine's stream as well. That is
            // part of what an operator asking "why is there no transcript" is
            // waiting on. Not before: the wait for an opt-in meeting's consent is
            // not part of it.
            noteStreamingSessionStarted(socketCallMap.callMetadata);
            await startTranscription(socketCallMap, server);
        }
        await sessions.afterStart(ws);
    } else if (callMetaData.callEvent === 'SPEAKER_CHANGE') {
        const socketData = sessions.sessionOf(ws);
        server.log.debug(
            `[${callMetaData.callEvent}]: [${callMetaData.callId}] - Received speaker change. Active speaker = ${callMetaData.activeSpeaker}`
        );

        if (socketData && socketData.callMetadata) {
            // We already know speaker name for the microphone channel (ch_1) - represented in callMetaData.agentId
            // (sent as localSpeakerName, or as agentId by older clients).
            // We should only use SPEAKER_CHANGE to track who is speaking on the incoming meeting channel (ch_0)
            // If the speaker is the same as the agentId, then we should ignore the event.
            const mic_channel_speaker = callMetaData.agentId;
            const activeSpeaker = callMetaData.activeSpeaker;
            if (activeSpeaker !== mic_channel_speaker) {
                server.log.debug(
                    `[${callMetaData.callEvent}]: [${callMetaData.callId}] - active speaker '${activeSpeaker}' assigned to meeting channel (ch_0) as name does not match mic channel (ch_1) speaker '${mic_channel_speaker}'`
                );
                // set active speaker in the socketData structure being used by startTranscribe results loop.
                socketData.callMetadata.activeSpeaker = callMetaData.activeSpeaker;
                // And where on the meeting's audio clock the page reported it, so a
                // meeting-audio row is named after who was shown during its audio
                // rather than when it was written (calleventdata/speaker-fusion.ts).
                pageSpeakersFor(socketData.callMetadata).record(
                    recordedAudioSeconds(socketData),
                    callMetaData.activeSpeaker
                );
            } else {
                server.log.debug(
                    `[${callMetaData.callEvent}]: [${callMetaData.callId}] - active speaker '${activeSpeaker}' not assigned to meeting channel (ch_0) as name matches mic channel (ch_1) speaker '${mic_channel_speaker}'`
                );
            }
        } else {
            // this is not a valid call metadata
            server.log.error(
                `[${callMetaData.callEvent}]: [${
                    callMetaData.callId
                }] - Invalid call metadata: ${stringifyCallMetaData(callMetaData)}`
            );
        }
    } else if (callMetaData.callEvent === 'START_VIDEO') {
        // Second socket dedicated to a fragmented-MP4 video stream for an
        // audio call with the same callId. Servers without video support
        // ignore this event (unknown callEvent) and drop the binary frames.
        if (!callMetaData.callId) {
            server.log.error(
                `[START_VIDEO]: [${clientIP}] - START_VIDEO missing callId; ignoring.`
            );
            pendingVideoChunks.drop(ws);
            return;
        }
        // AUTHORIZATION. A video stream is admitted for this callId only when
        // there is a live audio session for the same callId AND that session's
        // owner is the same verified Cognito subject as this caller. The callId
        // in the frame is client-supplied and is not used as evidence of
        // anything on its own; ownership comes from the verified token.
        const caller = getAuthenticatedCaller(request);
        const audioSession = findAudioSessionByCallId(callMetaData.callId);
        if (!audioSession) {
            server.log.error(
                `[START_VIDEO]: [${clientIP}][${callMetaData.callId}] - No active audio call for this callId; refusing video stream.`
            );
            ws.close(1008, 'no active call for callId');
            pendingVideoChunks.drop(ws);
            return;
        }
        if (
            !caller?.sub ||
            !audioSession.ownerSub ||
            audioSession.ownerSub !== caller.sub
        ) {
            server.log.error(
                `[START_VIDEO]: [${clientIP}][${callMetaData.callId}] - Caller does not own this call; refusing video stream.`
            );
            ws.close(1008, 'not authorized for callId');
            pendingVideoChunks.drop(ws);
            return;
        }
        bindLogContext({ callId: callMetaData.callId });
        if (audioSession.consent && !audioSession.consent.gateOpen) {
            server.log.warn(
                `[START_VIDEO]: [${clientIP}][${callMetaData.callId}] - The meeting's consent does not allow capture now; refusing video stream.`
            );
            ws.close(CONSENT_CLOSE.code, CONSENT_CLOSE.reason);
            pendingVideoChunks.drop(ws);
            return;
        }
        // Every streaming client's video follows Meeting Recording › Record
        // screen video from streaming clients, as the meeting's START read it.
        // With it off, a client that declares it handles a refusal is refused;
        // any other client's stream is withheld: accepted and discarded, so an
        // earlier desktop build that reconnects after every close keeps one
        // connection. On a deployment that does not record video the stream is
        // discarded whatever the setting (startVideoSession). The client type
        // plays no part (video-admission.ts videoAdmission).
        const admission = videoAdmission(
            {
                stackRecordsVideo: videoRecordingEnabled(),
                recordScreenVideo:
                    audioSession.sessionSettings?.recording.recordScreenVideo ?? RECORD_SCREEN_VIDEO_DEFAULT,
            },
            callMetaData.handlesRefusal === true
        );
        if (admission === 'withhold') {
            noteScreenVideoWithheld();
        }
        if (admission === 'refuse') {
            server.log.warn(
                `[START_VIDEO]: [${clientIP}][${callMetaData.callId}] - Screen video from streaming clients is off on this deployment; refusing video stream.`
            );
            ws.close(VIDEO_NOT_ENABLED_CLOSE.code, VIDEO_NOT_ENABLED_CLOSE.reason);
            pendingVideoChunks.drop(ws);
            return;
        }
        // Where the meeting's timeline is now, by the audio received: a video
        // stream that restarts is placed there, which leaves out any time the
        // audio connection was down, as the recording and transcript do.
        // A later session of a continued meeting is placed after the earlier
        // ones on the timeline, as its transcript is.
        // The video belongs to the audio session's capture session, as the
        // audio START checked it; the video frame's own field is not used.
        const session = startVideoSession(
            { ...callMetaData, sessionNumber: audioSession.callMetadata.sessionNumber },
            server,
            recordedAudioSeconds(audioSession),
            audioSession.callMetadata.sessionOffsetSeconds ?? 0,
            keyframeSourceFor(audioSession.captureSource),
            admission === 'withhold'
        );
        videoSocketMap.set(ws, session);
        // The chunks that arrived while this START_VIDEO was handled, in order,
        // before any that follow.
        for (const chunk of pendingVideoChunks.release(ws)) {
            writeVideoChunk(session, chunk, server);
        }
        // Tells the client its stream has a session here, so a connection
        // that drops from now on resumes it (docs/websocket-streaming-api.md,
        // "6.1.6 Screen Video"). Clients that read no frames ignore it.
        if (!session.discarding) {
            sendFrame(ws, videoStartedFrame(callMetaData.callId));
        }
    } else if (callMetaData.callEvent === 'END_VIDEO') {
        const session = videoSocketMap.get(ws);
        if (!session) {
            server.log.error(
                `[END_VIDEO]: [${clientIP}][${callMetaData.callId}] - END_VIDEO without START_VIDEO on this socket; ignoring.`
            );
            return;
        }
        videoSocketMap.delete(ws);
        // A withheld connection's session is its own; the meeting's is not its to end.
        if (!isStoredVideoSession(session)) {
            return;
        }
        await endVideoSession(session.callId, server, session.sessionNumber);
    } else if (callMetaData.callEvent === 'END') {
        const socketData = sessions.sessionOf(ws);
        if (!socketData || !socketData.callMetadata) {
            server.log.error(
                `[${callMetaData.callEvent}]: [${
                    callMetaData.callId
                }] - Received END without starting a call:  ${stringifyCallMetaData(
                    callMetaData
                )}`
            );
            return;
        }
        server.log.debug(
            `[${callMetaData.callEvent}]: [${
                callMetaData.callId
            }] - Received call end event from client, writing it to KDS:  ${stringifyCallMetaData(
                callMetaData
            )}`
        );

        callMetaData.shouldRecordCall = resolveShouldRecordCall(
            callMetaData.shouldRecordCall,
            socketData.callMetadata.shouldRecordCall ??
                (socketData.sessionSettings ?? (await getSessionSettings(server.log))).recording.recordAudio
        );
        await sessions.end(ws, socketData, callMetaData);
    }
};

/**
 * The three consent frames: CONSENT_SETTINGS (what a client's consent step
 * shows), CONSENT_OBJECTION and CONSENT_EVIDENCE (for the meeting this socket
 * started). True when the frame was one of them.
 *
 * The CONSENT_SETTINGS answer also says whether a streaming client may send
 * screen video (the same answer for every client), so the Stream Audio/Video
 * page and the browser extension offer video only where START_VIDEO would be
 * accepted. A meeting reads the setting again when it starts.
 */
const onConsentFrame = async (
    clientIP: string,
    ws: WebSocket,
    frame: Record<string, unknown>
): Promise<boolean> => {
    const kind = frame['callEvent'];
    if (kind === 'CONSENT_SETTINGS') {
        // The Meeting Recording setting is read as a meeting's START reads it
        // (one consistent read of the configuration, on the immediate tier), so
        // the answer matches what a START sent now would be held to. A client
        // asks once per connection, before its START.
        const [settings, sessionSettings] = await Promise.all([
            readConsentSettings(server.log),
            getSessionSettings(server.log),
        ]);
        const videoOffered = videoAllowed({
            stackRecordsVideo: videoRecordingEnabled(),
            recordScreenVideo: sessionSettings.recording.recordScreenVideo,
        });
        // Asked for only when the notice names it; without the API, nothing.
        const retentionText =
            settings && consentApi && noticeTemplateOf(settings).includes(RETENTION_PLACEHOLDER)
                ? await consentApi.retentionText()
                : '';
        sendFrame(
            ws,
            settings
                ? { ...settingsFrame(settings, retentionText), videoAllowed: videoOffered }
                : {
                    event: 'CONSENT_SETTINGS',
                    available: false,
                    message: 'The meeting consent settings could not be read; try again.',
                    videoAllowed: videoOffered,
                }
        );
        return true;
    }
    if (kind !== 'CONSENT_OBJECTION' && kind !== 'CONSENT_EVIDENCE') {
        return false;
    }
    // Only for the meeting this socket started: the frame's own callId is not
    // used to find one.
    // An ended meeting still on the connection (its recording uploading) is not
    // the one a frame is for: the frame waits for the START that follows it.
    const registered = sessions.sessionOf(ws);
    const socketData = registered && !registered.ended ? registered : undefined;
    if (!socketData) {
        const held = pendingConsentFrames.hold(ws, frame);
        if (held === 'held') {
            return true;
        }
        server.log.warn(`[CONSENT]: [${clientIP}] - ${kind} on a connection with no meeting; ignoring.`);
        sendFrame(ws, { event: 'CONSENT_STATE', code: 'NO_MEETING', message: `${kind} needs a started meeting on this connection.` });
        return true;
    }
    const callId = socketData.callMetadata.callId;
    if (kind === 'CONSENT_OBJECTION') {
        server.log.info(`[CONSENT]: [${clientIP}][${callId}] - The client reported an objection; stopping capture.`);
        if (socketData.consent) {
            void socketData.consent.objection({
                participantName: frame['participantName'] as string | undefined,
                source: frame['source'] as string | undefined,
                text: frame['text'] as string | undefined,
            });
        } else {
            // A meeting captured without a consent record: capture still stops.
            sendFrame(ws, {
                event: 'CONSENT_STATE',
                callId,
                captureAllowed: false,
                code: 'CONSENT_NOT_RECORDED',
                message: 'Capture stopped. The objection was not recorded, because this meeting has no consent record.',
            });
            await stopCaptureForConsent(ws, socketData, 'the client reported an objection');
        }
        return true;
    }
    if (!socketData.consent) {
        sendFrame(ws, {
            event: 'CONSENT_STATE',
            callId,
            code: 'EVIDENCE_REFUSED',
            message: 'Evidence can only be kept for a meeting with a consent record.',
        });
        return true;
    }
    void socketData.consent.evidence({
        image: frame['image'],
        capturedAt: frame['capturedAt'],
        note: frame['note'],
    });
    return true;
};

/** The meeting's consent record allows capture (open) or no longer does. */
const onConsentGate = (
    ws: WebSocket,
    socketData: SocketCallData,
    open: boolean,
    reason: string,
    discard = false
): void => {
    if (open) {
        if (!socketData.transcriptionStarted && !socketData.ended) {
            socketData.transcriptionStarted = true;
            noteStreamingSessionStarted(socketData.callMetadata);
            startTranscription(socketData, server).catch((error) => {
                server.log.error(
                    `[CONSENT]: [${socketData.callMetadata.callId}] - Could not start transcription: ${normalizeErrorForLogging(error)}`
                );
            });
        }
        return;
    }
    void (discard ? discardCaptureForConsent(ws, socketData, reason) : stopCaptureForConsent(ws, socketData, reason));
};

/**
 * Drop this connection's capture of a meeting that is not the caller's: its
 * streams, engine and temporary recording are released and the connection is
 * closed, with no end event and no recording written for that meeting.
 */
const discardCaptureForConsent = async (ws: WebSocket, socketData: SocketCallData, reason: string): Promise<void> => {
    const callMetaData = socketData.callMetadata;
    server.log.warn(`[CONSENT]: [${callMetaData.callId}] - Discarding this connection's capture: ${reason}.`);
    if (!socketData.ended) {
        socketData.ended = true;
        socketData.discarded = true;
        // Closed at once, now the session is marked ended (so the close is not
        // held for a reconnect); its engine and files are released after.
        try {
            ws.close(CONSENT_CLOSE.code, CONSENT_CLOSE.reason);
        } catch {
            // already closed
        }
        noteStreamingSessionEnded(callMetaData);
        socketData.writeRecordingStream?.end();
        socketData.audioInputStream?.end();
        socketData.audioInputStream?.destroy();
        try {
            // The capture is discarded, so there are no last rows to wait for.
            await stopMicrovmAsr(socketData, server, { finishWaitMs: ASR_FINISH_GRACE_MS });
        } catch (error) {
            server.log.error(
                `[CONSENT]: [${callMetaData.callId}] - Error stopping the MicroVM ASR engine: ${normalizeErrorForLogging(error)}`
            );
        }
        sessions.discard(ws, socketData);
        if (socketData.recordingTempPath) {
            await deleteTempFile(callMetaData, socketData.recordingTempPath);
        }
        // This connection's video of the meeting, if it streamed any, is
        // discarded too -- unless another live session on this task streams the
        // same meeting, whose video it would be.
        const sharedWithAnother = sessions.connectedSessions().some(
            (other) => other !== socketData && !other.ended && other.callMetadata.callId === callMetaData.callId
        );
        const sessionNumber = socketData.callMetadata.sessionNumber;
        const video = getVideoSession(callMetaData.callId, sessionNumber);
        if (video && !sharedWithAnother && !video.muxStarted) {
            video.discarding = true;
            await endVideoSession(callMetaData.callId, server, sessionNumber);
            closeVideoConnections(callMetaData.callId, sessionNumber, CONSENT_CLOSE);
        }
    }
    // A capture already ended: its connection may still be open.
    try {
        ws.close(CONSENT_CLOSE.code, CONSENT_CLOSE.reason);
    } catch {
        // already closed
    }
};

/**
 * Stop capturing a meeting for consent: its video stream is finalized, the
 * meeting is ended as if the client had sent END (what was captured while it
 * was allowed is kept), and the connection is closed so nothing more arrives.
 */
const stopCaptureForConsent = async (ws: WebSocket, socketData: SocketCallData, reason: string): Promise<void> => {
    const callId = socketData.callMetadata.callId;
    server.log.info(`[CONSENT]: [${callId}] - Ending the meeting: ${reason}.`);
    try {
        await endVideoSession(callId, server, socketData.callMetadata.sessionNumber);
    } catch (error) {
        server.log.error(`[CONSENT]: [${callId}] - Error ending the meeting's video: ${normalizeErrorForLogging(error)}`);
    }
    closeVideoConnections(callId, socketData.callMetadata.sessionNumber, CONSENT_CLOSE);
    try {
        // The connection is closed as soon as the session is marked ended; the
        // rows of the audio received before then are finished, and written
        // ahead of the END event, after it has closed.
        await sessions.end(ws, socketData, socketData.callMetadata, { closeConnection: CONSENT_CLOSE });
    } catch (error) {
        server.log.error(`[CONSENT]: [${callId}] - Error ending the meeting: ${normalizeErrorForLogging(error)}`);
    }
    try {
        ws.close(CONSENT_CLOSE.code, CONSENT_CLOSE.reason);
    } catch {
        // already closed
    }
};

const onWsClose = async (ws: WebSocket, code: number): Promise<void> => {
    ws.close(code);
    pendingConsentFrames.drop(ws);
    pendingVideoChunks.drop(ws);
    const videoSession = videoSocketMap.get(ws);
    if (videoSession) {
        // Video socket closed without END_VIDEO (crash / network drop). The
        // session survives a grace period for a client reconnect (fresh
        // START_VIDEO), then finalizes with whatever was received.
        server.log.debug(
            `[ON WSCLOSE]: [${videoSession.callId}] - Video socket closed without END_VIDEO.`
        );
        videoSocketMap.delete(ws);
        // As for END_VIDEO: a withheld connection leaves the meeting's session alone.
        if (isStoredVideoSession(videoSession)) {
            videoSocketDropped(videoSession.callId, server, videoSession.sessionNumber);
        }
        return;
    }
    await sessions.onConnectionClosed(ws);
};

/**
 * A meeting's recording once its END event is written: the WAV built from the
 * session's raw file and uploaded, or the raw file discarded when the meeting
 * is not recorded. Either way any video stream of the meeting is told the
 * audio is done.
 */
const finishRecording = async (socketData: SocketCallData, callMetaData: CallMetaData): Promise<void> => {
    // The raw file is complete only once its stream has flushed: the
    // WAV below is built by reading it back.
    const rawFlushed = finishWriting(socketData.writeRecordingStream);
    if (socketData.writeRecordingStream && socketData.recordingFileSize) {

        if (callMetaData.shouldRecordCall) {
            server.log.debug(
                `[${callMetaData.callEvent}]: [${
                    callMetaData.callId
                }] - Audio Recording enabled. Writing to S3.: ${stringifyCallMetaData(
                    callMetaData
                )}`
            );
            const header = createWavHeader(
                callMetaData.samplingRate,
                socketData.recordingFileSize
            );
            const rawPath =
                socketData.recordingTempPath ?? localRecordingPath(callMetaData, 'session', 'raw');
            const wavPath =
                socketData.recordingWavPath ?? localRecordingPath(callMetaData, 'session', 'wav');
            await rawFlushed;

            const readStream = fs.createReadStream(rawPath);
            const writeStream = fs.createWriteStream(wavPath);
            writeStream.write(header);
            for await (const chunk of readStream) {
                writeStream.write(chunk);
            }
            // Await the flush: the file is read back for the S3 upload
            // and (when video was recorded) by the ffmpeg mux.
            await new Promise<void>((resolve) =>
                writeStream.end(() => resolve())
            );

            const upload = await uploadRecording(
                recordingStore,
                {
                    prefix: RECORDING_FILE_PREFIX,
                    // Per session, so each session links its own first
                    // recording (calleventdata/meeting-session.ts).
                    baseName: recordingBaseName(
                        posixifyFilename(callMetaData.callId),
                        socketData.callMetadata
                    ),
                    wavPath,
                    rawPath,
                },
                server.log
            );
            await deleteTempFile(callMetaData, rawPath);

            // If a video stream was recorded for this call, hand the
            // WAV over so it can be muxed into the video MP4 (the
            // video session deletes it when done). Otherwise delete.
            const wavAdopted = notifyAudioRecordingDone(
                callMetaData.callId,
                wavPath,
                server,
                socketData.callMetadata.sessionNumber
            );
            if (!wavAdopted) {
                await deleteTempFile(callMetaData, wavPath);
            }

            server.log.info(
                `[${callMetaData.callEvent}]: [${callMetaData.callId}] - Recording ${upload.outcome}: ${upload.wavKey} (${socketData.recordingFileSize} bytes)`
            );
            // A session that already has a recording keeps it: this
            // connection's audio is stored beside it, not in its place, and is
            // linked as a further recording of the session, which leaves the
            // meeting's RecordingUrl as it is. A continued meeting's later
            // session has a name of its own, so its first recording is linked
            // as the session's (calleventdata/meeting-session.ts).
            const link = recordingLink(upload);
            if (link) {
                const recordingUrl = `https://${RECORDINGS_BUCKET_NAME}.s3.${AWS_REGION}.amazonaws.com/${upload.wavKey}`;
                await writeCallRecordingEvent(callMetaData, recordingUrl, server, {
                    additional: link === 'additional',
                });
            }
        } else {
            // No audio WAV to mux; let any video session finalize
            // video-only. The raw audio is not kept either.
            notifyAudioRecordingDone(callMetaData.callId, undefined, server, socketData.callMetadata.sessionNumber);
            await rawFlushed;
            if (socketData.recordingTempPath) {
                await deleteTempFile(callMetaData, socketData.recordingTempPath);
            }
            server.log.info(
                `[${callMetaData.callEvent}]: [${callMetaData.callId}] - Recording NOT uploaded: shouldRecordCall=${callMetaData.shouldRecordCall}.`
            );
            server.log.debug(
                `[${callMetaData.callEvent}]: [${
                    callMetaData.callId
                }] - Audio Recording disabled. Add s3 url event is not written to KDS. : ${stringifyCallMetaData(
                    callMetaData
                )}`
            );
        }
    } else {
        // No audio recording was produced (e.g. no audio bytes ever
        // arrived); let any video session finalize video-only.
        notifyAudioRecordingDone(callMetaData.callId, undefined, server, socketData.callMetadata.sessionNumber);
        await rawFlushed;
        if (socketData.recordingTempPath) {
            await deleteTempFile(callMetaData, socketData.recordingTempPath);
        }
        server.log.info(
            `[${callMetaData.callEvent}]: [${callMetaData.callId}] - Recording NOT uploaded: no audio was written (${socketData.recordingFileSize ?? 0} bytes).`
        );
    }
};
/** End a write stream and wait for it to flush; resolves at once when there is none. */
const finishWriting = (writable: fs.WriteStream | undefined): Promise<void> =>
    new Promise<void>((resolve) => {
        if (!writable || writable.writableFinished || writable.destroyed) {
            resolve();
            return;
        }
        writable.once('finish', () => resolve());
        writable.once('error', () => resolve());
        writable.end();
    });

/**
 * A session's local recording file: the meeting's callId, made safe as a file
 * name, plus a tag of the session's own.
 */
const localRecordingPath = (callMetaData: CallMetaData, sessionTag: string, extension: 'raw' | 'wav'): string => {
    const name = path
        .basename(`${posixifyFilename(callMetaData.callId)}.${sessionTag}.${extension}`)
        .replace(/[^a-zA-Z0-9._-]/g, '_');
    if (!name || name === '.' || name === '..') {
        throw new Error('Invalid recording filename provided');
    }
    return path.resolve(LOCAL_TEMP_DIR, name);
};

const deleteTempFile = async (
    callMetaData: CallMetaData,
    sourceFile: string
) => {
    // Ensure we're not deleting files outside of our designated directory
    if (!sourceFile.startsWith(LOCAL_TEMP_DIR)) {
        server.log.error(
            `[${callMetaData.callEvent}]: [${callMetaData.callId}] - Attempted to delete file outside of temp directory: ${sourceFile}`
        );
        return;
    }
    try {
        await fs.promises.unlink(sourceFile);
        server.log.debug(
            `[${callMetaData.callEvent}]: [${callMetaData.callId}] - Deleted tmp file ${sourceFile}`
        );
    } catch (err) {
        server.log.error(
            `[${callMetaData.callEvent}]: [${
                callMetaData.callId
            }] - Error deleting tmp file ${sourceFile} : ${normalizeErrorForLogging(
                err
            )}`
        );
    }
};

// Name a missing app client configuration once, before the first request is refused.
const clientWarning = clientConfigurationWarning(process.env['USERPOOL_CLIENT_IDS']);
if (clientWarning) {
    server.log.warn(`[WS SERVER STARTUP]: ${clientWarning}`);
}

// Start the websocket server on default port 3000 if no port supplied in environment variables
server.listen(
    {
        port: parseInt(process.env?.['SERVERPORT'] ?? '8080'),
        host: process.env?.['SERVERHOST'] ?? '127.0.0.1',
    },
    (err: Error | null) => {
        if (err) {
            server.log.error(
                `[WS SERVER STARTUP]: Error starting websocket server: ${normalizeErrorForLogging(
                    err
                )}`
            );
            process.exit(1);
        }
        server.log.debug(
            '[WS SERVER STARTUP]: Websocket server is ready and listening.'
        );
        server.log.info(`[[WS SERVER STARTUP]]: Routes: \n${server.printRoutes()}`);
    }
);

/**
 * Graceful shutdown. ECS sends SIGTERM on every deploy, scale-in, and
 * health-check replacement, then SIGKILLs after StopTimeout. End-of-call video
 * muxes run detached from the request path, so without this they are killed
 * mid-ffmpeg and the user's recording vanishes with no event and no error.
 *
 * We stop accepting new work, give in-flight muxes a bounded window to finish,
 * then exit. Keep SHUTDOWN_MUX_GRACE_MS below the container's StopTimeout.
 */
const SHUTDOWN_MUX_GRACE_MS = parseInt(
    process.env['SHUTDOWN_MUX_GRACE_MS'] || '90000',
    10
);
let shuttingDown = false;
const shutdown = async (signal: string): Promise<void> => {
    if (shuttingDown) {
        return;
    }
    shuttingDown = true;
    server.log.info(`[SHUTDOWN]: Received ${signal}; finishing in-flight work.`);

    // Meetings waiting for their client to reconnect will not get one from this
    // task: end them now, so their recordings are uploaded before it exits.
    await sessions.endHeldSessions();

    // Release ASR MicroVMs explicitly. Their maximumDurationInSeconds is only a
    // backstop, so without this a deploy or scale-in would leave one running
    // (and billing) per in-flight meeting until that ceiling expired.
    for (const socketData of sessions.connectedSessions()) {
        if (socketData.asr) {
            try {
                await stopMicrovmAsr(socketData, server, { finishWaitMs: ASR_FINISH_GRACE_MS });
            } catch (err) {
                server.log.error(
                    `[SHUTDOWN]: Error releasing the ASR MicroVM for ${socketData.callMetadata.callId}: ${normalizeErrorForLogging(err)}`
                );
            }
        }
    }

    try {
        await awaitPendingMuxes(server, SHUTDOWN_MUX_GRACE_MS);
    } catch (err) {
        server.log.error(
            `[SHUTDOWN]: Error waiting for in-flight video muxes: ${normalizeErrorForLogging(err)}`
        );
    }
    try {
        await server.close();
    } catch (err) {
        server.log.error(
            `[SHUTDOWN]: Error closing server: ${normalizeErrorForLogging(err)}`
        );
    }
    server.log.info('[SHUTDOWN]: Complete.');
    process.exit(0);
};
process.on('SIGTERM', () => void shutdown('SIGTERM'));
process.on('SIGINT', () => void shutdown('SIGINT'));
