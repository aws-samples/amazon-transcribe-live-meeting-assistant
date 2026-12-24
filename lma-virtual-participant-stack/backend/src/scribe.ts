// First, so the Configuration page's values are in the environment before this
// module reads it at import: see stack-settings.ts.
import './stack-settings.js';
import { noteParticipantActivity } from './meeting-liveness.js';
import {
    TranscribeStreamingClient,
    StartStreamTranscriptionCommand,
} from '@aws-sdk/client-transcribe-streaming';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { spawn, ChildProcess } from 'child_process';
import { createWriteStream } from 'fs';
import { details } from './details.js';
import {
    sendAddTranscriptSegment,
    meetingSegmentId,
    prepareTranscriptSegments,
    sendPreparedTranscriptSegments,
    sendAsrTranscriptSegment,
    sendStartMeeting,
    sendEndMeeting,
    kinesisStreamManager,
    vpTranscriptionContext,
} from './kinesis-stream.js';
import {
    AsrLease,
    AsrSegment,
    MicrovmAsrSession,
    acquireLease,
    fetchAsrRuntimeSwitches,
    releaseLease,
    resolveVpAsrEngine,
} from './asr-microvm-client.js';
import { voiceAssistant } from './voice-assistant.js';
import { meterTranscribeRequest, pcmSeconds } from './metering.js';
import { RosterTimeline } from './roster-timeline.js';
import { PartialNameHold } from './partial-name-hold.js';
import { SpeakerFusion } from './speaker-fusion.js';
import { CaptionNaming } from './caption-naming.js';
import { recordedAudio } from './recorded-audio.js';
import { noteParticipantSeen } from './consent-roster.js';
import {
    noteSpokenUtterance,
    singleSpeakerLine,
    spokenReplyAttribution,
    type UtteranceLine,
} from './spoken-replies.js';
import type { HeardResult, ListenerEngines, ListeningSession } from './consent-listener.js';
import {
    AddresseeVocabularies,
    PENDING_RECHECK_MS,
    addresseeVocabularyParams,
    functionLookup,
    streamLanguages,
} from './addressee-vocabulary.js';
import { agentSpeakingDetector } from './agent-speaking-detector.js';
import { configuredWakePhrases, foldWakeSpellings, isStopTalkingRequest } from './stop-request.js';
import { OpenPartialTracker, assistantRowSpan, onAssistantTurn } from './translator-transcript.js';
import {
    PcmQueue,
    StereoInterleaver,
    assistantSegmentFromResult,
    isOwnIdentity,
    resultChannel,
    writesAssistantChannel,
} from './transcribe-channels.js';
import { createLogger } from './logger.js';
import { LOCAL_CHANNEL, REMOTE_CHANNEL } from './channels.js';

const log = createLogger('scribe');

const ASR_STOP_RELEASE_TIMEOUT_MS = 10_000;
// How long stopping transcription waits for a MicroVM that is still being
// acquired or started, so the audio captured meanwhile is transcribed before
// the meeting's END event. A cold launch takes about 20 seconds.
const ASR_STOP_STARTING_WAIT_MS = 120_000;
// How long the END event waits for transcript rows still being sent to Kinesis.
const SEGMENT_SEND_DRAIN_TIMEOUT_MS = 10_000;

/**
 * How late the platform reports a change of active speaker, on both engines.
 *
 * The Zoom SDK monitor polls every 3 seconds, so its changes arrive up to 3 s
 * late (2 s allowed). The Zoom web client reports through a DOM observer as the
 * change happens: measured on a three-person Zoom meeting, it showed the VP as
 * active 0.08-0.36 s (median 0.16 s) after the VP's own audio started, and other
 * participants' changes landed in the gap before their first transcribed word,
 * so no allowance is made. Other platforms get 0.75 s.
 * ASR_ROSTER_LAG_SECONDS overrides all of them.
 */
export function rosterLagSeconds(
    platform: string = details.invite.meetingPlatform,
    zoomMethod: string = details.zoomMethod,
): number {
    const configured = Number.parseFloat(process.env.ASR_ROSTER_LAG_SECONDS ?? '');
    if (Number.isFinite(configured) && configured >= 0) {
        return configured;
    }
    if (platform.toUpperCase() === 'ZOOM') {
        return zoomMethod === 'sdk' ? 2.0 : 0;
    }
    return 0.75;
}

// Global current speaker (matching Python)
let currentSpeaker = "none";
// The latest active speaker who is not the VP itself. On the two-channel stream
// the participants' channel never carries the assistant's voice, so its rows are
// never attributed to the VP even while the platform shows the VP speaking.
let currentParticipantSpeaker = "none";

// Local testing mode - skip AWS services
const isLocalTest = process.env.LOCAL_TEST === 'true';

/**
 * Maximum bytes per Transcribe `AudioChunk`.
 *
 * ffmpeg's stdout is consumed with `for await`, so the buffer size is whatever
 * Node's opportunistic read happens to return — not a fixed frame. When the read
 * loop stalls briefly (CPU pressure from Chromium + avatar + video recording) a
 * burst of audio accumulates and the next read can exceed Transcribe's per-frame
 * limit. The request is then rejected with "Your stream is too big. Reduce the
 * frame size and try your request again." and, before this fix, transcription
 * aborted for the rest of the meeting (GitHub #536).
 *
 * 16 KB = 512 ms at 16 kHz mono PCM16 (16000 * 2 bytes/s), 256 ms on the
 * two-channel stream. Comfortably under the service limit while keeping frames
 * large enough not to add per-frame overhead, and a whole number of stereo
 * frames (4 bytes each).
 */
export const MAX_AUDIO_CHUNK_BYTES = 16 * 1024;

/**
 * Split a PCM buffer into frames no larger than `maxBytes`.
 *
 * Slices rather than drops: every byte is forwarded, in order, so no audio is
 * lost. Buffers already within the limit are passed through as-is (no copy), so
 * the common case costs nothing.
 */
export function frameAudioChunk(
    chunk: Buffer,
    maxBytes: number = MAX_AUDIO_CHUNK_BYTES,
): Buffer[] {
    if (chunk.length <= maxBytes) return [chunk];
    const frames: Buffer[] = [];
    for (let offset = 0; offset < chunk.length; offset += maxBytes) {
        frames.push(chunk.subarray(offset, Math.min(offset + maxBytes, chunk.length)));
    }
    return frames;
}

/**
 * True when a Transcribe error is a transient framing/throughput complaint
 * rather than a permanent misconfiguration.
 *
 * "Your stream is too big" arrives as a BadRequestException, which the
 * non-retryable predicate would otherwise treat as a fatal configuration error —
 * aborting the meeting's transcription and logging a message about
 * TRANSCRIBE_LANGUAGE_CODE that has nothing to do with the actual failure.
 * Reconnecting is both correct and safe: the retry path already preserves the
 * transcript timeline via transcribeTimeOffsetSeconds (GitHub #292).
 */
export function isTransientFramingError(error: { message?: string }): boolean {
    const message = error?.message || '';
    return /stream is too big|reduce the frame size/i.test(message);
}

// True when a Transcribe streaming error indicates the SessionId we tried to
// resume is no longer valid (expired / closed / unknown), so the next attempt
// must start a fresh session rather than reuse the stale id. Kept in sync with
// the equivalent check in the WebSocket transcriber (transcribe.ts).
const isStaleSessionError = (error: any): boolean => {
    const message = (error?.message ?? '').toLowerCase();
    // Require the word "session" on every message-based match: otherwise
    // unrelated errors that merely contain "has expired" (e.g. the STS
    // "security token ... has expired" credential error) would be misread as a
    // stale SessionId and needlessly discard a still-valid session.
    return (
        (message.includes('session') &&
            (message.includes('expired') ||
                message.includes('not found') ||
                message.includes('invalid'))) ||
        error?.name === 'SessionExpiredException'
    );
};

/**
 * The language, custom vocabulary and redaction parameters of an Amazon
 * Transcribe streaming request, from this VP's settings: the same for the
 * meeting's transcription and for listening for spoken consent replies.
 * Throws when language identification is asked for without the languages.
 */
export function transcribeLanguageParams(): {
    params: Record<string, unknown>;
    langCode: string;
    langOptions: string;
    preferredLang: string;
} {
    const params: Record<string, unknown> = {};
    const langCode = details.transcribeLanguageCode;
    const langOptions = (details.transcribeLanguageOptions || '')
        .split(',')
        .map((s) => s.trim())
        .filter((s) => s.length > 0)
        .join(',');
    // 'None' is the stack parameter's "not set" value (its default), and the
    // Configuration page can store it too; Transcribe accepts only a language
    // code here, so treat it as unset, as the WebSocket transcriber does.
    const rawPreferredLang = (details.transcribePreferredLanguage || '').trim();
    const preferredLang = /^none$/i.test(rawPreferredLang) ? '' : rawPreferredLang;

    if (langCode === 'identify-language' || langCode === 'identify-multiple-languages') {
        if (!langOptions) {
            throw new Error(
                `TRANSCRIBE_LANGUAGE_CODE='${langCode}' requires TRANSCRIBE_LANGUAGE_OPTIONS ` +
                `(at least two comma-separated language codes, e.g. 'en-US,hi-IN').`,
            );
        }
        if (langCode === 'identify-multiple-languages') {
            params.IdentifyMultipleLanguages = true;
        } else {
            params.IdentifyLanguage = true;
        }
        params.LanguageOptions = langOptions;
        if (preferredLang) {
            params.PreferredLanguage = preferredLang;
        }
    } else {
        params.LanguageCode = langCode;
    }

    if (details.customVocabularyName) {
        params.VocabularyName = details.customVocabularyName;
    }

    if (details.enableContentRedaction && langCode === 'en-US') {
        params.ContentRedactionType = details.transcribeContentRedactionType;
    }
    return { params, langCode, langOptions, preferredLang };
}

export class TranscriptionService {
    // FFmpeg: combined_audio.monitor → Transcribe (mono stream) and the recording.
    // On the two-channel stream it feeds the recording only.
    private process: ChildProcess | null = null;
    private novaAudioProcess: ChildProcess | null = null;  // FFmpeg: meeting_audio.monitor → Nova (NOT the recording)
    // pacat: meeting audio → combined_audio. This is the SOLE route for meeting
    // audio into the sink the recordings (and the mono Transcribe stream) read,
    // and it must stay an ACTIVE stream:
    // a module-loopback alone let the null sink idle/suspend and combined_audio
    // went digitally silent (peak amplitude 0 over 50s) while meeting_audio still
    // had audio (GitHub #569).
    private meetingToCombinedPipe: ChildProcess | null = null;
    private startTime: number | null = null;
    // Cumulative timeline offset (seconds) applied to Transcribe timestamps.
    // Amazon Transcribe resets Item.StartTime/EndTime to 0 on every new
    // StartStreamTranscription request (reusing SessionId does NOT resume the
    // timeline). On each reconnect we advance this by the highest EndTime seen
    // so transcript segments continue the meeting timeline instead of jumping
    // back to 0 and overlapping earlier segments (GitHub #292). Kept consistent
    // with the WebSocket transcriber (transcribe.ts).
    private transcribeTimeOffsetSeconds = 0;
    // Set by handleTranscriptEvents when Transcribe closes the result stream
    // server-side while the meeting is still live (idle / duration limit /
    // transient close). It unblocks writeAudio's spin loop so the session's
    // Promise.all resolves and the retry loop reconnects instead of hanging with
    // a dead transcription pipe (GitHub #292). Mirrors the WebSocket
    // transcriber's clean-close reconnect (transcribe.ts).
    private reconnectRequested = false;
    // The two-channel Transcribe input of the current session (see
    // transcribe-channels.ts); null on the mono stream.
    private stereoQueue: PcmQueue | null = null;
    private readonly sampleRate = 16000; // in hertz
    // Audio bytes the current Transcribe request has carried, silence included:
    // the request is billed for every second it was sent. Reset per request.
    private sessionAudioBytes = 0;
    // Channels and meeting-timeline start of the current Transcribe request:
    // with sessionAudioBytes, the position of the audio Transcribe has been
    // sent, on the same clock as its item times plus the session offset.
    private sessionChannels = 1;
    private sessionClockBase = 0;
    private transcribeClient: TranscribeStreamingClient;
    // Live only while this meeting is transcribed by the on-demand MicroVM engine: one
    // session per audio source, like Stream Audio's two channels.
    private meetingSession: MicrovmAsrSession | null = null;
    private agentSession: MicrovmAsrSession | null = null;
    private agentAudioProcess: ChildProcess | null = null;  // FFmpeg: agent_output.monitor → assistant channel/session
    private engineRuns = 0;
    private engineTimeBase = 0;
    private sessionsFinishing: Promise<void> = Promise.resolve();
    /** Transcript rows on their way to Kinesis, so the END event can be sent after them. */
    private readonly segmentSends = new Set<Promise<void>>();
    private microvmRun: Promise<boolean> | null = null;
    // The engine run is acquiring its MicroVM or waiting for its sessions.
    private microvmStarting = false;
    // The MicroVM the running engine transcription uses, while it runs.
    private microvmLease: AsrLease | null = null;
    // A MicroVM acquired to listen for spoken consent replies before
    // transcription started, handed to transcription when consent is granted,
    // so the meeting does not launch a second one.
    private pendingLease: AsrLease | null = null;
    // The session listening for spoken consent replies on a MicroVM, if any.
    private listenerSession: MicrovmAsrSession | null = null;
    // Amazon Transcribe took over from the MicroVM engine for this meeting.
    private fellBackToTranscribe = false;
    // Serialises MicroVM acquisition between transcription and the consent
    // listener (withLeaseLock).
    private leaseLock: Promise<void> = Promise.resolve();
    // The meeting has ended: no MicroVM is acquired for listening any more.
    private meetingOver = false;
    private readonly rosterTimeline = new RosterTimeline([details.lmaIdentity, details.scribeIdentity]);
    // Which attendee each of the on-demand engine's voice ids is attributed to
    // (speaker-fusion.ts), for the engine session in `speakerFusionSession`:
    // ids are renumbered by every session, so a new one starts a new vote.
    private speakerFusion = new SpeakerFusion();
    private speakerFusionSession: string | undefined;
    // The same session's evidence from the platform's captions (caption-naming.ts).
    private captionNaming = new CaptionNaming();
    // Whether voice separation is on for this meeting, once transcription has read it.
    private voiceSeparation = false;
    // The name each open live row shows, held against flicker (partial-name-hold.ts).
    private partialNames = new PartialNameHold();
    private isTranscribing = false;
    private mockTranscriptionInterval: NodeJS.Timeout | null = null;
    
    // Wake phrase detection and transcript buffering
    private transcriptBuffer: Array<{
        text: string;
        timestamp: number;
        isPartial: boolean;
    }> = [];
    private bufferWindowMs = 10000; // Keep last 10 seconds
    private wakePhrases: string[];
    private preConnectTriggered = false;
    private wakeDetectionTimestamp: number | null = null;

    // A participant row whose final never arrives because its Transcribe
    // session ended is closed from its last partial (see translator-transcript.ts).
    private readonly openPartials = new OpenPartialTracker();
    // Wall clock of the first audio frame of the current Transcribe session,
    // which is where that session's Item times start from.
    private transcribeClockStartMs: number | null = null;
    // Transcript-timeline position at which the assistant's audio last started.
    private agentSpeechStartedAt: number | null = null;
    private lastAssistantRowEnd = 0;
    private assistantRows = 0;
    private assistantTurnSubscription: (() => void) | null = null;
    // The "LMA" custom vocabularies of the session listening for spoken consent
    // replies on Amazon Transcribe (addressee-vocabulary.ts); null without the
    // stack's vocabulary function, or once a request using one was refused.
    private addresseeVocabularies: AddresseeVocabularies | null = null;

    constructor() {
        // In local test mode, explicitly use default provider which checks credentials file first
        // Otherwise use default credential chain (EC2 instance role in production)
        const clientConfig: any = {
            region: process.env.AWS_REGION || 'us-east-1',
        };
        
        if (isLocalTest) {
            log.info('Using AWS credentials from environment/file for local testing');
            // Disable EC2 metadata to force credentials from environment or file
            process.env.AWS_EC2_METADATA_DISABLED = 'true';
            clientConfig.credentials = defaultProvider();
        }
        
        this.transcribeClient = new TranscribeStreamingClient(clientConfig);
        const vocabularyLookup = functionLookup(process.env.ADDRESSEE_VOCABULARY_FUNCTION_ARN || '', clientConfig.region);
        this.addresseeVocabularies = vocabularyLookup ? new AddresseeVocabularies(vocabularyLookup) : null;
        
        // Initialize voice assistant wake phrases from environment variable
        this.wakePhrases = configuredWakePhrases();
        log.info('Wake phrases configured:', this.wakePhrases);
    }

    /**
     * The audio a Transcribe session reads.
     *
     * @param recordingStream the meeting's S3 audio recording, always written
     *   from combined_audio.monitor (meeting + assistant mixed), so it contains
     *   everything in the transcript and matches the video recording, which
     *   captures the same source. It used to be fed from the meeting-ONLY
     *   capture, which left the voice assistant's replies out of every
     *   recording.
     * @param stereo send the two-channel stream (transcribe-channels.ts):
     *   participants on ch_0 from meeting_audio.monitor, the assistant on ch_1
     *   from agent_output.monitor. Otherwise combined_audio is sent as mono.
     */
    private async *audioStream(recordingStream?: NodeJS.WritableStream, stereo = false) {

        // combined_audio.monitor (meeting + agent): Transcribe's input on the
        // mono stream; on the two-channel stream it feeds only the recording.
        this.process = spawn('ffmpeg', [
            '-f',
            'pulse',
            '-i',
            'combined_audio.monitor',
            '-ac',
            '1',
            '-ar',
            String(this.sampleRate),
            '-acodec',
            'pcm_s16le',
            '-f',
            's16le',
            '-loglevel',
            'warning',
            '-',
        ]);

        // Add error handler for ffmpeg process
        this.process.on('error', (error: any) => {
            const msg = `FFmpeg process error: ${error.message}`;
            if (isLocalTest) {
                log.error(msg + ' (non-fatal in local test)');
            } else {
                log.error(msg + ' (fatal in production)');
            }
        });

        this.process.stderr?.on('data', (data: any) => {
            const msg = data.toString();
            if (!msg.includes('size=') && !msg.includes('time=')) {
                log.info('FFmpeg stderr:', msg.trim());
            }
        });

        // The recording's only writer, always fed from the combined capture.
        // While capture is off it records silence of the same length, as the
        // engines are sent, so the recording stays on the transcript's clock
        // through a pause (see recorded-audio.ts).
        const record = (chunk: Buffer): void => {
            if (recordingStream) {
                recordingStream.write(recordedAudio(chunk, details.start));
            }
        };

        let source: AsyncIterable<Buffer> = this.process.stdout!;
        let interleaver: StereoInterleaver | null = null;
        if (stereo) {
            // Recorded straight from the capture; what Transcribe hears is
            // built from the two separate sources below.
            this.process.stdout?.on('data', record);
            const queue = new PcmQueue();
            const stereoPcm = new StereoInterleaver();
            interleaver = stereoPcm;
            this.stereoQueue = queue;
            // The meeting fan-out (Nova's input and the pacat route into
            // combined_audio) is started here rather than in writeAudio, so the
            // participants' channel is the same capture Nova hears.
            this.startMeetingAudioFanout((chunk) => queue.push(stereoPcm.pushLeft(chunk)));
            this.startAgentAudioCapture((chunk) => queue.push(stereoPcm.pushRight(chunk)));
            source = queue;
            log.info('Transcribe input: two channels (ch_0 participants, ch_1 voice assistant)');
        }

        try {
            for await (const chunk of source) {
                // On the mono stream, record exactly what Transcribe hears,
                // before framing: the frames below are subarrays of this chunk,
                // so writing them instead would cost an extra write per frame.
                if (!stereo) {
                    record(chunk);
                }
                // Cap the frame size (see MAX_AUDIO_CHUNK_BYTES). ffmpeg can hand
                // over a buffer larger than Transcribe accepts, which used to
                // abort transcription for the rest of the meeting (GitHub #536).
                // The cap is a whole number of stereo frames, so a split never
                // separates a sample's two channels.
                for (const frame of frameAudioChunk(chunk)) {
                    this.sessionAudioBytes += frame.length;
                    if (!details.start) {
                        // Before the meeting starts, send silence of the same
                        // length so the stream stays open without capturing audio.
                        yield { AudioEvent: { AudioChunk: Buffer.alloc(frame.length) } };
                    } else {
                        yield { AudioEvent: { AudioChunk: frame } };
                    }
                }
                if (!this.startTime) {
                    this.startTime = Date.now();
                }
                if (this.transcribeClockStartMs === null) {
                    this.transcribeClockStartMs = Date.now();
                }
            }
        } catch (error: any) {
            const msg = `Audio stream error: ${error.message}`;
            if (error.code === 'ERR_STREAM_PREMATURE_CLOSE' || !this.isTranscribing) {
                log.info(msg + ' (expected during transcription teardown, non-fatal)');
                return;
            }
            if (isLocalTest) {
                log.info(msg + ' (non-fatal in local test)');
            } else {
                log.error(msg + ' (fatal in production)');
                throw error;
            }
        } finally {
            if (interleaver) {
                const ms = (samples: number) => Math.round((samples / this.sampleRate) * 1000);
                log.info(
                    `Transcribe two-channel input ended: silence inserted participants=${ms(interleaver.paddedLeftSamples)}ms ` +
                        `assistant=${ms(interleaver.paddedRightSamples)}ms`,
                );
            }
        }
    }

    private formatTimestamp(timestamp: number): string {
        const dateTime = new Date(timestamp);
        return dateTime.toLocaleTimeString('en-US', {
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
        });
    }

    async startTranscription(): Promise<void> {
        if (this.isTranscribing) {
            log.info('Transcription already running');
            return;
        }

        log.info('Starting transcription service');
        this.isTranscribing = true;
        this.subscribeToAssistantTurns();

        // The deployment's runtime switch, read per meeting; ASR_ENGINE overrides it
        // per VP. A MicroVM that cannot be acquired falls through to Amazon Transcribe.
        // Read while the voice assistant starts, since START names the engine.
        const switchesRead = fetchAsrRuntimeSwitches();
        
        // Start voice assistant if enabled
        if (voiceAssistant.isEnabled()) {
            try {
                await voiceAssistant.start();
                log.info('✓ Voice assistant started alongside transcription');
            } catch (error) {
                log.error('Failed to start voice assistant:', error);
                // Non-critical - continue with transcription
            }
        }

        const switches = await switchesRead;
        // The same switch both engines honour. On the on-demand engine it is
        // passed into the session below; on Amazon Transcribe it tells the
        // segment builder to recover turns from the per-item speaker labels,
        // which this path has always requested and never read.
        kinesisStreamManager.setDiarization(switches.diarizeVirtualParticipant);
        this.voiceSeparation = switches.diarizeVirtualParticipant === true;
        // Transcribe rows are named from the same roster timeline as the
        // engine's, by each word's span on the meeting timeline.
        kinesisStreamManager.setRosterLookup((start, end) => this.rosterNameFor(start, end));
        // A row of speech carries the platform's id for the participant it is
        // named after, where the join gives one (platform-speakers.ts).
        kinesisStreamManager.setPlatformIdLookup((start, end, speaker) =>
            this.rosterTimeline.platformIdFor(start, end, speaker, rosterLagSeconds()),
        );
        // And their voice labels' evidence from what the platform actually
        // showed, exactly as the engine's rows count it.
        kinesisStreamManager.setRosterCoverage((start, end) => this.rosterCoverageFor(start, end));
        // And who the platform had shown without a change until a run's end,
        // for a short run its proven label does not name (speaker-fusion.ts).
        kinesisStreamManager.setRosterSteadySpeaker((end) => this.rosterTimeline.steadySpeaker(end, rosterLagSeconds()));
        if (switches.diarizeVirtualParticipant) {
            log.info('[DIARIZATION] VP voice separation is on for this meeting');
        }
        const engine = resolveVpAsrEngine(switches);
        if (engine !== 'microvm') {
            // A MicroVM that listened for spoken consent replies is not needed.
            await this.releasePendingLease();
        }
        // Stored on the meeting record by START; written again below if Amazon
        // Transcribe takes over from the MicroVM.
        kinesisStreamManager.setTranscriptionContext(
            vpTranscriptionContext(engine, switches.diarizeVirtualParticipant, details.transcribeLanguageCode),
        );

        // Send start meeting event to Kinesis
        try {
            await sendStartMeeting();
        } catch (error: any) {
            if (error.name === 'AccessDeniedException') {
                log.info('Note: Kinesis permission error expected during local testing');
            } else {
                log.error('Failed to send start meeting event:', error);
            }
        }

        // In local test mode, skip Kinesis/AppSync but still run transcription if agent is enabled
        // (Transcription provides audio stream for ElevenLabs agent)

        // maxRetries bounds CONSECUTIVE failed (re)connects, not the total over
        // the life of the meeting. A session that ran long enough resets the
        // counter (see healthySessionMs), so a long meeting is not aborted
        // merely because it accumulated a handful of transient reconnects spread
        // across an hour. Kept consistent with the WebSocket transcriber
        // (transcribe.ts, GitHub #292).
        const maxRetries = 5;
        const retryDelay = 5000; // 5 seconds
        const healthySessionMs = 10_000;
        let sessionId: string | undefined;
        let consecutiveFailures = 0;

        // The recording write stream spans the WHOLE meeting, not one Transcribe
        // session. Open it ONCE in append mode and reuse it across reconnects —
        // recreating it per session (truncate mode) would discard everything
        // recorded before each reconnect. writeAudio no longer closes it; it is
        // closed once when the meeting ends (below).
        const recordingStream = createWriteStream(details.tmpRecordingFilename, { flags: 'a' });

        if (engine === 'microvm') {
            const ran = await this.runMicrovmTranscription(recordingStream, switches.diarizeVirtualParticipant);
            if (ran) {
                this.finishMeeting(recordingStream);
                return;
            }
            log.warn('[ASR] MicroVM ASR unavailable; Amazon Transcribe takes over for the rest of this meeting');
            this.fellBackToTranscribe = true;
            // In the background: a lost event is logged by sendRecord, and
            // transcription does not wait on it.
            void kinesisStreamManager.sendTranscriptionContext(
                vpTranscriptionContext('transcribe', switches.diarizeVirtualParticipant, details.transcribeLanguageCode),
            );
        }

        // Loop over Transcribe sessions for the life of the meeting. Each
        // iteration is one StartStreamTranscription session; we reconnect when a
        // session ends unexpectedly (clean server-side close or transient error)
        // while the meeting is still live.
        for (;;) {
            if (!this.isTranscribing || !details.start) {
                log.info('Meeting ended - stopping transcription session loop');
                break;
            }
            this.reconnectRequested = false;
            this.transcribeClockStartMs = null;
            const sessionStartMs = Date.now();
            // With a voice assistant, the participants and the assistant go on
            // separate channels of one stream, so Transcribe never merges a
            // participant's speech and the assistant's into one row. Without
            // one, agent_output is always silent and the mono stream from
            // combined_audio is the meeting audio alone.
            const stereo = voiceAssistant.isEnabled();
            // Metered once per request, before any reconnect: Transcribe bills an
            // accepted request for the audio it was sent (15-second minimum) and
            // nothing for one it refused.
            this.sessionAudioBytes = 0;
            this.sessionChannels = stereo ? 2 : 1;
            this.sessionClockBase = this.transcribeTimeOffsetSeconds;
            let requestAccepted = false;
            let requestMetered = false;
            const redactionApplied = Boolean(details.enableContentRedaction && details.transcribeLanguageCode === 'en-US');
            const meterRequest = async (): Promise<void> => {
                if (!requestAccepted || requestMetered) {
                    return;
                }
                requestMetered = true;
                await meterTranscribeRequest(
                    kinesisStreamManager.currentCallId,
                    pcmSeconds(this.sessionAudioBytes, this.sampleRate, stereo ? 2 : 1),
                    { redaction: redactionApplied, channels: stereo ? 2 : 1 },
                );
            };
            try {
                const transcriptionParams: any = {
                    AudioStream: this.audioStream(recordingStream, stereo),
                    MediaSampleRateHertz: this.sampleRate,
                    MediaEncoding: 'pcm',
                    // Stream-level; with two channels the labels are read on
                    // the participants' channel only.
                    ShowSpeakerLabel: true,
                };
                if (stereo) {
                    // Billed for the stream's duration, like one mono stream.
                    transcriptionParams.EnableChannelIdentification = true;
                    transcriptionParams.NumberOfChannels = 2;
                }

                const { params: languageParams, langCode, langOptions, preferredLang } = transcribeLanguageParams();
                Object.assign(transcriptionParams, languageParams);

                if (sessionId) {
                    transcriptionParams.SessionId = sessionId;
                    log.info(`Resuming transcription session: ${sessionId}`);
                } else if (transcriptionParams.IdentifyMultipleLanguages || transcriptionParams.IdentifyLanguage) {
                    const mode = transcriptionParams.IdentifyMultipleLanguages ? 'multi' : 'single';
                    log.info(
                        `Starting new transcription session with language identification (${mode}) ` +
                        `options=[${langOptions}]${preferredLang ? ` preferred=${preferredLang}` : ''}`,
                    );
                } else {
                    log.info(`Starting new transcription session with language: ${langCode}`);
                }

                const command = new StartStreamTranscriptionCommand(transcriptionParams);
                const response = await this.transcribeClient.send(command);
                requestAccepted = true;

                if (!sessionId) {
                    sessionId = response.SessionId;
                    log.info(`New transcription session ID: ${sessionId}`);
                    
                    await this.markActive();
                }

                // In local test mode, wrap with error handlers to prevent crashes
                // In production, let errors propagate to crash the task
                if (isLocalTest) {
                    try {
                        await Promise.all([
                            this.writeAudio(response, stereo).catch(err => {
                                log.error('Audio write error (non-fatal in local test):', err.message);
                                return Promise.resolve();
                            }),
                            this.handleTranscriptEvents(response, stereo).catch(err => {
                                log.error('Transcript event error (non-fatal in local test):', err.message);
                                return Promise.resolve();
                            })
                        ]);
                    } catch (streamError: any) {
                        log.error('Stream processing error (non-fatal in local test):', streamError.message);
                    }
                } else {
                    // Production mode - let errors crash the task
                    await Promise.all([
                        this.writeAudio(response, stereo),
                        this.handleTranscriptEvents(response, stereo)
                    ]);
                }
                await meterRequest();

                // The session's result stream ended WITHOUT throwing. If the
                // meeting is still live this is an unexpected server-side close
                // (Amazon Transcribe closes streams on its own schedule — idle
                // behaviour, session duration limits, transient close). Reconnect
                // instead of returning, which previously left the client
                // streaming audio into a dead transcription pipe (GitHub #292).
                if (this.isTranscribing && details.start) {
                    this.teardownSessionProcesses();
                    // A session that ran long enough is healthy — reset the
                    // consecutive-failure counter so ordinary periodic reconnects
                    // never accumulate toward maxRetries. An immediate clean close
                    // (<healthySessionMs) DOES count, so a session that opens and
                    // instantly closes over and over cannot reconnect forever.
                    if (Date.now() - sessionStartMs >= healthySessionMs) {
                        consecutiveFailures = 0;
                    } else {
                        consecutiveFailures += 1;
                        if (consecutiveFailures >= maxRetries) {
                            log.error(`Max consecutive reconnects (${maxRetries}) reached on clean close. Transcription stopped.`);
                            break;
                        }
                    }
                    log.info(
                        `Transcribe result stream closed while meeting is live; reconnecting. ` +
                        `timeOffset: ${this.transcribeTimeOffsetSeconds.toFixed(2)}s`,
                    );
                    await new Promise(resolve => setTimeout(resolve, 1000));
                    continue;
                }

                log.info('Transcription completed successfully');
                break;

            } catch (error: any) {
                // nosemgrep: javascript.lang.security.audit.unsafe-formatstring.unsafe-formatstring -- ECMAScript template literals do not interpret util.format specifiers
                log.error(`Transcription error (consecutive failure ${consecutiveFailures + 1}/${maxRetries}):`, error.message);
                await meterRequest();

                // A framing/throughput complaint is transient, so it must be
                // checked FIRST: "Your stream is too big" is a
                // BadRequestException with httpStatusCode 400 and would otherwise
                // match every clause below, aborting the meeting's transcription
                // and blaming the language configuration (GitHub #536).
                const isNonRetryable =
                    !isTransientFramingError(error) &&
                    (error.name === 'BadRequestException' ||
                        error.name === 'ValidationException' ||
                        error.name === 'InvalidParameterException' ||
                        error.$metadata?.httpStatusCode === 400 ||
                        error.message?.includes('validation error') ||
                        error.message?.includes('non-retryable streaming request'));

                // If the resumed SessionId is no longer valid (expired / closed /
                // not found / invalid), clear it so the next retry starts a FRESH
                // session; the cumulative time offset keeps the timeline continuous.
                // Kept consistent with isStaleSessionError() in the WebSocket
                // transcriber (transcribe.ts).
                if (isStaleSessionError(error)) {
                    log.info(`Transcribe SessionId '${sessionId}' is stale/expired - will start a new session on retry`);
                    sessionId = undefined;
                }
                
                // Promise.all rejects the instant handleTranscriptEvents throws,
                // WITHOUT waiting for the concurrent writeAudio — so its spin
                // loop is now orphaned. Signal it to exit (it polls every 100ms)
                // so it can't linger as an idle timer. Safe against the loop-top
                // reset: every retry path below waits ≥1s before the next
                // iteration clears the flag, far longer than the poll interval.
                this.reconnectRequested = true;

                // Kill the session's FFmpeg/pacat processes to prevent
                // ERR_STREAM_PREMATURE_CLOSE from bubbling up as an uncaught
                // exception; they are respawned on the next (re)connect.
                this.teardownSessionProcesses();

                if (isNonRetryable) {
                    // Only mention the language settings when the error is
                    // plausibly about them. Pointing at TRANSCRIBE_LANGUAGE_* for
                    // every 400 sent a real investigation down the wrong path
                    // (GitHub #536): the failing request was an oversized audio
                    // frame and the language configuration was correct.
                    const looksLanguageRelated = /language|vocabulary|LanguageCode|LanguageOptions/i.test(
                        error.message || '',
                    );
                    log.error(
                        `Non-retryable Transcribe error — aborting without further retries: ${error.message}` +
                            (looksLanguageRelated
                                ? ' Check TRANSCRIBE_LANGUAGE_CODE / TRANSCRIBE_LANGUAGE_OPTIONS / TRANSCRIBE_PREFERRED_LANGUAGE.'
                                : ''),
                    );
                    break;
                }

                // Stop retrying once the meeting has ended — no point restarting
                // a session for a call that is over.
                if (!this.isTranscribing || !details.start) {
                    log.info('Meeting ended - not retrying transcription session.');
                    break;
                }

                // Count only CONSECUTIVE failures: a session that ran long enough
                // before failing is treated as healthy and resets the counter,
                // so a long meeting is not aborted by transient reconnects spread
                // across it (GitHub #292).
                if (Date.now() - sessionStartMs >= healthySessionMs) {
                    consecutiveFailures = 0;
                }
                consecutiveFailures += 1;

                if (consecutiveFailures >= maxRetries) {
                    log.error(`Max consecutive retries (${maxRetries}) reached. Transcription stopped.`);
                    break;
                }

                log.warn(`Retrying in ${retryDelay / 1000} seconds (consecutive failure ${consecutiveFailures}/${maxRetries})...`);
                await new Promise(resolve => setTimeout(resolve, retryDelay));
            }
        }

        this.finishMeeting(recordingStream);
    }

    /** Report ACTIVE once transcription is actually producing, whichever engine runs it. */
    private async markActive(): Promise<void> {
        const vpId = process.env.VIRTUAL_PARTICIPANT_ID;
        if (!vpId) {
            return;
        }
        try {
            const { VirtualParticipantStatusManager } = await import('./status-manager.js');
            const statusManager = new VirtualParticipantStatusManager(vpId);
            await statusManager.setActive();
            log.info(`VP ${vpId} status: ACTIVE (transcription started)`);
        } catch (error) {
            log.warn(`Failed to update VP status to ACTIVE: ${error}`);
        }
    }

    /** Meeting is over: close the recording stream exactly once and mark the service stopped. */
    private finishMeeting(recordingStream: NodeJS.WritableStream): void {
        try {
            recordingStream.end();
        } catch (error: any) {
            log.error('Failed to close recording stream:', error?.message ?? error);
        }
        this.isTranscribing = false;
        log.info('Transcription service stopped');
    }

    /**
     * Transcribe on the MicroVM engine. Returns false if no MicroVM could be acquired
     * or the engine never became ready, so the caller falls back to Amazon Transcribe;
     * otherwise returns when the meeting ends or the session exhausts its retries.
     */
    private async runMicrovmTranscription(
        recordingStream: NodeJS.WritableStream,
        diarize: boolean,
    ): Promise<boolean> {
        const run = this.runMicrovmTranscriptionOnce(recordingStream, diarize);
        this.microvmRun = run;
        try {
            return await run;
        } finally {
            if (this.microvmRun === run) {
                this.microvmRun = null;
            }
        }
    }

    private async runMicrovmTranscriptionOnce(
        recordingStream: NodeJS.WritableStream,
        diarize: boolean,
    ): Promise<boolean> {
        const callId = kinesisStreamManager.currentCallId;
        const run = this.engineRuns;
        this.engineRuns += 1;
        // The sessions exist, and the meeting is captured, before the MicroVM
        // does: a session holds what it is pushed until it connects (up to
        // ASR_MAX_PENDING_BYTES) and sends it as its first audio, so the
        // seconds a MicroVM takes to launch are transcribed rather than lost.
        // The endpoint is filled in once the MicroVM is acquired.
        const common = {
            callId,
            lease: { endpointUrl: '' } as AsrLease,
            run,
            timeBaseSeconds: Math.max(this.engineTimeBase, this.transcribeTimeOffsetSeconds),
            // A paused meeting is not over: the sessions stay up and are fed silence.
            isMeetingLive: () => this.isTranscribing,
        };
        const meetingSession = new MicrovmAsrSession({
            ...common,
            channel: REMOTE_CHANNEL,
            diarize,
            onSegment: (segment) => this.handleMeetingAsrSegment(segment),
        });
        const agentSession = voiceAssistant.isEnabled() && details.meetingMode !== 'translator'
            ? new MicrovmAsrSession({
                  ...common,
                  channel: LOCAL_CHANNEL,
                  diarize: false,
                  onSegment: (segment) => this.handleAgentAsrSegment(segment),
              })
            : null;
        const sessions = [meetingSession, agentSession].filter(
            (session): session is MicrovmAsrSession => session !== null,
        );
        // Set now, so rows and roster changes are timed on these sessions' clock
        // from the first captured byte. Stopping transcription leaves them to
        // this run while it is still starting (microvmStarting).
        this.meetingSession = meetingSession;
        this.agentSession = agentSession;

        // Both feeds start together so the two engine clocks share one meeting
        // timeline, and with the recording (teed by audioStream below), so the
        // recording starts where the transcript does.
        this.startMeetingAudioFanout((chunk) => meetingSession.pushPcm(chunk));
        if (agentSession) {
            this.startAgentAudioCapture((chunk) => agentSession.pushPcm(chunk));
        }
        let fellBack = false;
        let capturing = true;
        let agentGaveUpLogged = false;
        const capture = (async () => {
            try {
                // The combined stream is consumed only for the recording tee and
                // liveness; the engine hears the two separate sources above.
                for await (const frame of this.audioStream(recordingStream)) {
                    void frame;
                    if (!this.isTranscribing || !capturing) {
                        break;
                    }
                    if (meetingSession.hasGivenUp) {
                        log.error('[ASR] MicroVM ASR session gave up; Amazon Transcribe takes over for the rest of this meeting');
                        fellBack = true;
                        break;
                    }
                    if (agentSession?.hasGivenUp && !agentGaveUpLogged) {
                        log.error("[ASR LOCAL] session gave up; the assistant's audio is no longer transcribed (Nova Sonic replies are written from its own text)");
                        agentGaveUpLogged = true;
                    }
                }
            } catch (error: any) {
                log.error(`[ASR] audio stream error: ${error?.message || error}`);
            }
        })();
        const stopCapture = async (): Promise<void> => {
            capturing = false;
            this.teardownSessionProcesses();
            await capture;
            this.engineTimeBase = Math.max(
                this.engineTimeBase,
                meetingSession.audioSeconds,
                agentSession?.audioSeconds ?? 0,
            );
        };

        this.microvmStarting = true;
        try {
            // Under the lease lock, so a MicroVM the consent listener is acquiring
            // at this moment is waited for and taken over, never acquired twice.
            const { lease, handedOver } = await this.withLeaseLock(async () => {
                // The MicroVM that listened for spoken consent replies, when there
                // is one: it is this meeting's, and its listening session is closing.
                const pending = this.pendingLease;
                this.pendingLease = null;
                const acquired = pending ?? (await acquireLease(callId, kinesisStreamManager.sessionNumber)) ?? null;
                if (acquired && this.isTranscribing) {
                    this.microvmLease = acquired;
                }
                return { lease: acquired, handedOver: pending !== null };
            });
            if (!lease) {
                // Amazon Transcribe takes over. The audio captured meanwhile is in
                // the recording, so its clock starts after it.
                await stopCapture();
                await this.finishMicrovmSessions();
                this.transcribeTimeOffsetSeconds = Math.max(this.transcribeTimeOffsetSeconds, this.engineTimeBase);
                return false;
            }
            if (handedOver) {
                log.info('[ASR] transcribing on the MicroVM that listened for spoken consent replies');
            }
            for (const session of sessions) {
                session.updateLease(lease);
            }
            const agentReady = agentSession ? agentSession.start() : Promise.resolve(true);
            const meetingReady = await meetingSession.start();
            if (!this.isTranscribing) {
                // The meeting ended while the MicroVM was acquired or started. Its
                // capture has stopped; what the sessions held went to the engine as
                // they connected, and finishing them flushes the rows for it.
                await agentReady;
                log.info(
                    `[ASR] the meeting ended while the MicroVM was starting; finishing the ${meetingSession.audioSeconds.toFixed(1)}s of audio captured meanwhile`,
                );
                await capture;
                await this.finishMicrovmSessions();
                await this.releaseMicrovm(meetingSession);
                return true;
            }
            if (!meetingReady) {
                log.error('[ASR] MicroVM ASR session never became ready');
                await stopCapture();
                // Finish first, or the sessions keep reconnecting against a released MicroVM.
                await this.finishMicrovmSessions();
                await this.releaseMicrovm(meetingSession);
                this.transcribeTimeOffsetSeconds = Math.max(this.transcribeTimeOffsetSeconds, this.engineTimeBase);
                return false;
            }
            void agentReady.then((ready) => {
                if (!ready && this.agentSession === agentSession) {
                    log.warn("[ASR LOCAL] session not ready at start; the assistant's replies appear once it connects");
                }
            });
        } finally {
            this.microvmStarting = false;
        }
        log.info(
            `[ASR] MicroVM ASR active for ${callId} (speaker labels: ${meetingSession.speakerLabelsActive}, assistant channel: ${agentSession ? LOCAL_CHANNEL : 'none'})`,
        );
        await this.markActive();

        try {
            await capture;
        } finally {
            await stopCapture();
            await this.finishMicrovmSessions();
            await this.releaseMicrovm(meetingSession);
        }
        if (fellBack) {
            this.transcribeTimeOffsetSeconds = Math.max(this.transcribeTimeOffsetSeconds, this.engineTimeBase);
            return false;
        }
        return true;
    }

    private async finishMicrovmSessions(): Promise<void> {
        const sessions = [this.meetingSession, this.agentSession].filter(
            (session): session is MicrovmAsrSession => session !== null,
        );
        this.meetingSession = null;
        this.agentSession = null;
        const finishing = Promise.all(
            sessions.map(async (session) => {
                try {
                    await session.finish();
                } catch (error: any) {
                    log.error(`[ASR] error finishing MicroVM session: ${error?.message || error}`);
                }
            }),
        );
        this.sessionsFinishing = Promise.all([this.sessionsFinishing, finishing]).then(() => undefined);
        await this.sessionsFinishing;
    }

    private async releaseMicrovm(session: MicrovmAsrSession): Promise<void> {
        this.microvmLease = null;
        if (!session.microvmId) {
            return; // ASR_DIRECT_ENDPOINT: nothing was launched
        }
        // A session listening for spoken consent replies on the same MicroVM
        // must not keep reconnecting to one that is gone.
        if (this.listenerSession?.microvmId === session.microvmId) {
            await this.finishListenerSession();
        }
        try {
            await releaseLease(session.microvmId);
            log.info(`[ASR] released ASR MicroVM ${session.microvmId}`);
        } catch (error: any) {
            log.error(`[ASR] error releasing MicroVM ${session.microvmId}: ${error?.message || error}`);
        }
    }

    /**
     * A meeting row: the attendee the platform showed for most of the row, or
     * with per-voice labels on, the attendee its voice id has been proven to
     * (speaker-fusion.ts), plus the voice id. A partial is named the same way
     * from the engine's provisional label, held against flicker within its row
     * (partial-name-hold.ts).
     */
    private handleMeetingAsrSegment(segment: AsrSegment): void {
        const lag = rosterLagSeconds();
        if (segment.session !== this.speakerFusionSession) {
            this.speakerFusion = new SpeakerFusion();
            this.speakerFusionSession = segment.session;
            this.partialNames = new PartialNameHold();
            this.captionNaming = new CaptionNaming();
        }
        const byVoiceAndPage = this.speakerFusion.attribute({
            label: segment.speaker,
            pageName: this.rosterTimeline.speakerFor(segment.startSec, segment.endSec, lag),
            coverage: segment.isPartial
                ? undefined
                : this.rosterTimeline.coverage(segment.startSec, segment.endSec, lag),
            isPartial: segment.isPartial,
            rowId: segment.segmentId,
            startSec: segment.startSec,
            endSec: segment.endSec,
            steadyPage: segment.isPartial ? undefined : this.rosterTimeline.steadySpeaker(segment.endSec, lag),
        });
        // A voice the platform's captions name wins over the page's name
        // (caption-naming.ts); a partial adds no evidence.
        const fused = segment.isPartial
            ? this.captionNaming.namePartial(segment.speaker, byVoiceAndPage)
            : this.captionNaming.nameFinal(
                  {
                      label: segment.speaker,
                      text: segment.text,
                      startSec: segment.startSec,
                      endSec: segment.endSec,
                      rowId: segment.segmentId,
                  },
                  byVoiceAndPage,
              );
        let attribution = fused;
        if (segment.isPartial) {
            attribution = this.partialNames.hold(segment.segmentId, fused);
        } else {
            // Logged so how often a live row's name is corrected at its final
            // can be counted from the VP log alone.
            const live = this.partialNames.close(segment.segmentId);
            if (live !== undefined && live.name !== fused.name) {
                log.info(
                    `[ASR] row ${segment.segmentId} renamed at its final: ${live.name} (${live.source}) -> ${fused.name} (${fused.source})`,
                );
            }
        }
        const speaker = attribution.speaker;
        if (!segment.isPartial) {
            // A spoken consent reply or objection, attributed to the attendee
            // the row is named after (without the voice id, which is no name),
            // exactly as the Amazon Transcribe path attributes one
            // (spokenReplySpeaker). An objection stops capture at once; this
            // row, the objection's own words said while capture was on, still
            // closes the row its partials opened. The row is the reply's own
            // line of the transcript, named as it is stored, so a reply read
            // from it is linked to the row's speaker.
            // Where the platform held one participant steadily over the row,
            // the reply is theirs, as the fusion names the row.
            const line = { segmentId: meetingSegmentId(segment.segmentId), channel: REMOTE_CHANNEL, speaker: speaker ?? '' };
            const held = this.speakerFusion.heldSteadily(
                segment.startSec,
                this.rosterTimeline.steadySpeaker(segment.endSec, lag),
                [segment.speaker],
            );
            noteSpokenUtterance({ ...spokenReplyAttribution([line], null, held), text: segment.text });
        }
        this.trackSegmentSend(sendAsrTranscriptSegment({
            channel: REMOTE_CHANNEL,
            segmentId: segment.segmentId,
            startTime: segment.startSec,
            endTime: segment.endSec,
            transcript: segment.text,
            isPartial: segment.isPartial,
            speaker,
            languageCode: segment.languageCode,
        }).catch((error) => {
            log.error('Failed to send transcript to Kinesis:', error);
        }));

        // Wake-phrase detection works on the text alone; the engine sends no word
        // timings on this path, so the caption log (which needs them) is skipped.
        this.processTranscriptResult({
            IsPartial: segment.isPartial,
            Alternatives: [{ Transcript: segment.text, Items: [] }],
        });
    }

    /** The assistant's own voice from its own session: labelled as the VP, never diarized, never a wake phrase. */
    private handleAgentAsrSegment(segment: AsrSegment): void {
        this.trackSegmentSend(sendAsrTranscriptSegment({
            channel: LOCAL_CHANNEL,
            segmentId: segment.segmentId,
            startTime: segment.startSec,
            endTime: segment.endSec,
            transcript: segment.text,
            isPartial: segment.isPartial,
            speaker: this.vpName(),
            languageCode: segment.languageCode,
        }).catch((error) => {
            log.error('Failed to send transcript to Kinesis:', error);
        }));
    }

    private spawnPcmCapture(source: string, label: string): ChildProcess {
        const capture = spawn('ffmpeg', [
            '-f', 'pulse',
            '-i', source,
            '-ac', '1',
            '-ar', '16000',
            '-acodec', 'pcm_s16le',
            '-f', 's16le',
            '-loglevel', 'warning',
            '-',
        ]);
        capture.stderr?.on('data', (data: any) => {
            const msg = data.toString();
            if (!msg.includes('size=') && !msg.includes('time=')) {
                log.info('FFmpeg (%s): %s', label, msg.trim());
            }
        });
        return capture;
    }

    /** The assistant's own voice (agent_output.monitor) for its transcript session; silence while paused. */
    private startAgentAudioCapture(onPcm: (chunk: Buffer) => void): void {
        this.agentAudioProcess = this.spawnPcmCapture('agent_output.monitor', 'assistant audio');
        this.agentAudioProcess.on('error', (error: any) => {
            log.error(`FFmpeg (assistant audio) process error: ${error.message}`);
        });
        this.agentAudioProcess.stdout?.on('data', (chunk: Buffer) => {
            if (!this.isTranscribing) {
                return;
            }
            onPcm(details.start ? chunk : Buffer.alloc(chunk.length));
        });
    }

    /** Meeting audio to combined_audio, the voice assistant and, on the engine path, the meeting session. */
    private startMeetingAudioFanout(onMeetingPcm?: (chunk: Buffer) => void): void {
        // The only writer of meeting audio on combined_audio (entrypoint.sh has no
        // loopback for it); an active pacat stream also keeps the null sink from
        // suspending (#542, #569).
        this.meetingToCombinedPipe = spawn('pacat', [
            '--playback',
            '--device=combined_audio',
            '--format=s16le',
            '--rate=16000',
            '--channels=1',
            '--raw',
            '--latency-msec=80',
        ]);

        this.meetingToCombinedPipe.on('error', (error: any) => {
            log.error(`pacat (meeting→combined) error: ${error.message}`);
        });

        this.meetingToCombinedPipe.stderr?.on('data', (data: any) => {
            const msg = data.toString().trim();
            if (msg) log.info(`pacat (meeting→combined): ${msg}`);
        });

        this.novaAudioProcess = this.spawnPcmCapture('meeting_audio.monitor', 'meeting audio');

        // Add error handlers for the process
        this.novaAudioProcess.on('error', (error: any) => {
            const msg = `FFmpeg (Nova audio) process error: ${error.message}`;
            if (isLocalTest) {
                log.error(msg + ' (non-fatal in local test)');
            } else {
                log.error(msg + ' (fatal in production)');
                throw error;
            }
        });

        // Process audio chunks from meeting_audio.monitor
        this.novaAudioProcess.stdout?.on('data', async (chunk: Buffer) => {
            if (!this.isTranscribing) {
                return;
            }
            if (!details.start) {
                // Paused: nothing is forwarded, but the engine clock keeps meeting time.
                onMeetingPcm?.(Buffer.alloc(chunk.length));
                return;
            }
            try {
                // Not written to the recording: this stream is meeting-only (Nova
                // must not hear itself); audioStream() tees the recording from
                // combined_audio.monitor. Sole route into combined_audio (#542).
                if (this.meetingToCombinedPipe?.stdin && !this.meetingToCombinedPipe.stdin.destroyed) {
                    this.meetingToCombinedPipe.stdin.write(chunk);
                }

                if (voiceAssistant.isEnabled() && voiceAssistant.isActive() && voiceAssistant.isActivated()) {
                    voiceAssistant.sendAudioChunk(chunk);
                }
                onMeetingPcm?.(chunk);
            } catch (error: any) {
                const msg = `Audio chunk processing error: ${error.message}`;
                if (isLocalTest) {
                    log.info(msg + ' (non-fatal in local test)');
                } else {
                    log.error(msg);
                    throw error;
                }
            }
        });
    }

    private processTranscriptResult(result: any): void {
        const transcript = result.Alternatives?.[0]?.Transcript || '';
        const isPartial = result.IsPartial;
        const timestamp = Date.now();
        
        if (transcript) {
            log.debug(`📝 Transcribed: "${transcript}" (IsPartial: ${isPartial})`);
            // Speech on the participants' channel: the meeting is live
            // (meeting-liveness.ts). The voice assistant's own channel is not.
            if (!isPartial && result.ChannelId !== 'ch_1') noteParticipantActivity('participant speech');
        }
        
        // Detect wake phrase in partials to pre-warm the voice agent connection
        if (isPartial && transcript && !this.preConnectTriggered) {
            if (this.detectWakePhrase(transcript)) {
                log.info('⚡ Wake phrase detected in PARTIAL transcript — pre-connecting voice agent');
                this.preConnectTriggered = true;
                this.wakeDetectionTimestamp = timestamp;
                voiceAssistant.preConnect().catch(err => {
                    log.error('Pre-connect error (non-fatal):', err);
                });
            }
        }
        
        // On completed segments, activate with full context if wake phrase was detected
        if (!isPartial && transcript) {
            this.transcriptBuffer.push({ text: transcript, timestamp, isPartial });
            
            // Trim old entries
            const cutoff = timestamp - this.bufferWindowMs;
            this.transcriptBuffer = this.transcriptBuffer.filter(t => t.timestamp > cutoff);

            // The translator's spoken controls are read from this transcript
            // as well as from the model's own (nova-agent.ts). Before the
            // branches below, which do nothing in translator mode.
            if (voiceAssistant.isEnabled()) {
                voiceAssistant.noteParticipantUtterance?.(transcript);
            }

            // "Hey Alex, stop talking" while the assistant is already answering.
            // The wake phrase on its own would be dropped here, because
            // handleWakePhraseDetected has nothing to do for an assistant that
            // is already activated — so recognise the stop intent and hand it to
            // the provider.
            //
            // This route is the guarantee, not the mechanism. It is expected to
            // get there first, because a tool call needs the model to hear the
            // audio and decide where this needs only a finalized segment — so
            // the provider holds it briefly to let the model answer out loud,
            // and acts if the model does not. Which route actually arrived
            // first, and which silenced the assistant, is in the provider's
            // `[stop-request]` log lines.
            const stopRequested =
                voiceAssistant.isEnabled() &&
                voiceAssistant.isActivated() &&
                isStopTalkingRequest(transcript, this.wakePhrases);

            if (stopRequested) {
                // No log line of its own. The provider reports the route, the
                // flags and the timings, which is what a stop request has to be
                // diagnosed from, and a second copy of the utterance here would
                // add nothing but another copy of participant speech. (It is
                // not kept out of the log stream altogether — every completed
                // segment is logged above.)
                //
                // A stop request never starts a conversation, so drop any
                // pre-connect armed by the wake phrase in this utterance. The
                // reset keys off recognising the request, not off the provider
                // acting on it: translator mode declines, and an armed flag
                // would otherwise pull the following segment into the
                // wake-phrase branch below whether it is addressed or not.
                this.preConnectTriggered = false;
                this.wakeDetectionTimestamp = null;
                voiceAssistant.requestStopTalking('stop requested in transcript');
            } else if (this.detectWakePhrase(transcript) || this.preConnectTriggered) {
                const detectionTime = this.wakeDetectionTimestamp || timestamp;
                // Reset pre-connect state for next wake phrase
                this.preConnectTriggered = false;
                this.wakeDetectionTimestamp = null;

                this.handleWakePhraseDetected(detectionTime);
            }
        }
        
        for (const item of result.Alternatives?.[0]?.Items ?? []) {
            const word = item.Content;
            const wordType = item.Type;
            
            if (wordType === 'pronunciation') {
                // Add the cumulative reconnect offset (see transcribeTimeOffsetSeconds)
                // so captions stay on the meeting timeline after a session restart.
                const timestamp =
                    this.startTime! + ((item.StartTime! + this.transcribeTimeOffsetSeconds) * 1000);
                const speaker = this.getCurrentSpeaker();
                
                const formattedTime = this.formatTimestamp(timestamp);
                
                // Check if we should append to existing caption or create new one
                if (
                    details.captions.length === 0 ||
                    !details.captions[details.captions.length - 1]
                        .split(': ')[0]
                        .includes(speaker)
                ) {
                    details.captions.push(`[${formattedTime}] ${speaker}: ${word}`);
                } else {
                    details.captions[details.captions.length - 1] += ` ${word}`;
                }
            } else if (wordType === 'punctuation') {
                if (details.captions.length > 0) {
                    details.captions[details.captions.length - 1] += word;
                }
            }
        }
    }

    private getCurrentSpeaker(): string {
        if (details.speakers.length === 0) {
            return 'Unknown';
        }

        const currentTime = Date.now();
        // Find the most recent speaker
        let currentSpeaker = 'Unknown';
        for (const speaker of details.speakers) {
            if (speaker.timestamp <= currentTime) {
                currentSpeaker = speaker.name;
            } else {
                break;
            }
        }
        return currentSpeaker;
    }

    // Kill the FFmpeg/pacat trio spawned for a single Transcribe session so the
    // next (re)connect starts them fresh. Used by the retry loop between
    // sessions (reconnect on clean close or error) AND by stopTranscription.
    // Deliberately does NOT touch isTranscribing, the recording stream, or the
    // Kinesis/voice-assistant lifecycle — those span the whole meeting.
    private teardownSessionProcesses(): void {
        if (this.stereoQueue) {
            this.stereoQueue.end();
            this.stereoQueue = null;
        }
        if (this.process) {
            try { this.process.kill(); } catch (_) { /* ignore */ }
            this.process = null;
        }
        if (this.novaAudioProcess) {
            try { this.novaAudioProcess.kill(); } catch (_) { /* ignore */ }
            this.novaAudioProcess = null;
        }
        if (this.agentAudioProcess) {
            try { this.agentAudioProcess.kill(); } catch (_) { /* ignore */ }
            this.agentAudioProcess = null;
        }
        if (this.meetingToCombinedPipe) {
            try {
                if (this.meetingToCombinedPipe.stdin && !this.meetingToCombinedPipe.stdin.destroyed) {
                    this.meetingToCombinedPipe.stdin.end();
                }
                this.meetingToCombinedPipe.kill();
            } catch (_) { /* ignore */ }
            this.meetingToCombinedPipe = null;
        }
    }

    async stopTranscription(): Promise<void> {
        log.info('Stopping transcription service');
        this.isTranscribing = false;

        this.teardownSessionProcesses();

        // A MicroVM that only listened for spoken consent replies (nobody
        // consented, so transcription never took it over) is released here,
        // after any acquisition still under way.
        this.meetingOver = true;
        await this.releasePendingLease();

        // Flush the engine's tail utterance now; the run loop's own teardown releases
        // the MicroVM once the capture process above has ended its audio stream.
        // A run still acquiring or starting its MicroVM is left to finish its
        // sessions itself, and waited for longer: a session finished before it
        // connects drops the audio it holds, and the run sends that audio and
        // finishes it, so those rows are written before the END event below.
        const starting = this.microvmStarting;
        if (!starting) {
            await this.finishMicrovmSessions();
        }
        const run = this.microvmRun;
        if (run) {
            const waitMs = starting ? ASR_STOP_STARTING_WAIT_MS : ASR_STOP_RELEASE_TIMEOUT_MS;
            await Promise.race([
                run.catch(() => false),
                new Promise<void>((resolve) => setTimeout(resolve, waitMs).unref()),
            ]);
        }

        // Stop voice assistant if running
        if (voiceAssistant.isEnabled()) {
            try {
                await voiceAssistant.stop();
                log.info('✓ Voice assistant stopped');
            } catch (error) {
                log.error('Error stopping voice assistant:', error);
            }
        }

        // After the rows already on their way, the last utterance's final among
        // them: the summary is made from the transcript when END arrives.
        await this.awaitSegmentSends();

        // Send end meeting event to Kinesis
        try {
            await sendEndMeeting();
        } catch (error: any) {
            if (error.name === 'AccessDeniedException') {
                log.info('Note: Kinesis permission error expected during local testing');
            } else {
                log.error('Failed to send end meeting event:', error);
            }
        }
    }

    /**
     * Keep a transcript row's send until it completes. Records for one meeting
     * share a partition key, but two puts in flight at once can still land in
     * either order, so a final sent just before the END event could otherwise
     * land after it, where the end-of-meeting summary does not see it.
     */
    private trackSegmentSend(send: Promise<void>): void {
        this.segmentSends.add(send);
        void send.finally(() => this.segmentSends.delete(send));
    }

    /** Wait, bounded, for every transcript row already on its way to Kinesis. */
    private async awaitSegmentSends(timeoutMs = SEGMENT_SEND_DRAIN_TIMEOUT_MS): Promise<void> {
        if (this.segmentSends.size === 0) {
            return;
        }
        let timer: NodeJS.Timeout | undefined;
        await Promise.race([
            Promise.all([...this.segmentSends]),
            new Promise<void>((resolve) => {
                timer = setTimeout(resolve, timeoutMs);
                timer.unref();
            }),
        ]);
        clearTimeout(timer);
    }

    /** The latest participant other than the VP the platform showed speaking, or "none". */
    get participantSpeaker(): string {
        return currentParticipantSpeaker;
    }

    /**
     * One final participant result of the live Amazon Transcribe stream, for
     * the consent flow, with the lines it is written as. Where the platform
     * held one participant steadily over it (SpeakerFusion.heldSteadily), the
     * reply is theirs, as its rows are. Otherwise it is
     * attributed as its lines are named, so the consent record and the
     * transcript name the same person (spokenReplyAttribution): written as one
     * speaker's lines, it is theirs and linked to its line; written under
     * several names, it is the one the platform showed for most of the result
     * if a row is named after them, unlinked, and otherwise nobody's. A
     * result that could not be built into lines writes no row, and is the
     * platform's majority name's, unlinked.
     */
    private noteSpokenResult(
        result: any,
        sessionOffsetSeconds: number,
        fallbackSpeaker: string,
        lines: readonly UtteranceLine[] = [],
    ): void {
        const text = result.Alternatives?.[0]?.Transcript || '';
        if (!text.trim()) {
            return;
        }
        const start = sessionOffsetSeconds + (result.StartTime ?? 0);
        const end = sessionOffsetSeconds + (result.EndTime ?? result.StartTime ?? 0);
        // Before anybody is shown, the participant last reported, as rows are named then.
        const shownMost = this.rosterNameFor(start, end) ?? fallbackSpeaker;
        const labels = (result.Alternatives?.[0]?.Items ?? []).map((item: any) => item?.Speaker);
        const held = kinesisStreamManager.pageHeldSteadily(start, end, labels);
        noteSpokenUtterance({ ...spokenReplyAttribution(lines, shownMost, held), text });
    }

    // ─── Listening for spoken consent replies ────────────────────────────────

    /**
     * The engines the consent listener (consent-listener.ts) streams the
     * meeting audio to while consent is awaited: the meeting's own engine,
     * chosen as transcription chooses it, on sessions of their own. What they
     * hear goes only to the listener: nothing here writes to Kinesis or the
     * recording, feeds the voice assistant, or logs what was said.
     */
    consentListenerEngines(): ListenerEngines {
        return {
            resolveEngine: async () => {
                // The engine transcription is running on, or fell back to.
                if (this.meetingSession && !this.meetingSession.hasGivenUp) {
                    return 'microvm';
                }
                if (this.fellBackToTranscribe) {
                    return 'transcribe';
                }
                return resolveVpAsrEngine(await fetchAsrRuntimeSwitches());
            },
            openMicrovm: (onFinal, onEnded) => this.openListenerMicrovm(onFinal, onEnded),
            openTranscribe: async (onFinal, onEnded) => this.openListenerTranscribe(onFinal, onEnded),
            captureMeetingAudio: (onPcm) => {
                // Meeting audio only (never the voice assistant's), straight to
                // the listener: not into combined_audio, so not the recording.
                const capture = this.spawnPcmCapture('meeting_audio.monitor', 'consent listening');
                capture.on('error', (error: any) => {
                    log.error(`FFmpeg (consent listening) process error: ${error.message}`);
                });
                capture.stdout?.on('data', (chunk: Buffer) => onPcm(chunk));
                return () => {
                    try { capture.kill(); } catch (_) { /* ignore */ }
                };
            },
        };
    }

    /**
     * A MicroVM session for the listener: on the MicroVM transcription is using
     * when it runs (it is fed silence while capture is withheld), or else on one
     * acquired for the purpose and kept for transcription to take over.
     */
    private async openListenerMicrovm(
        onFinal: (result: HeardResult) => void,
        onEnded: () => void,
    ): Promise<ListeningSession | null> {
        const callId = kinesisStreamManager.currentCallId;
        // Under the lease lock: transcription acquiring its MicroVM at this
        // moment is waited for, and its MicroVM used, never a second one.
        const { lease, acquiredHere } = await this.withLeaseLock(async () => {
            const current = this.microvmLease ?? this.pendingLease;
            if (current || this.meetingOver) {
                return { lease: current, acquiredHere: false };
            }
            const acquired = (await acquireLease(callId, kinesisStreamManager.sessionNumber)) ?? null;
            this.pendingLease = acquired;
            return { lease: acquired, acquiredHere: acquired !== null };
        });
        if (!lease) {
            return null;
        }
        let closed = false;
        const session = new MicrovmAsrSession({
            callId,
            lease,
            channel: REMOTE_CHANNEL,
            diarize: false,
            isMeetingLive: () => !closed,
            onSegment: (segment) => {
                if (!segment.isPartial) {
                    onFinal({ text: segment.text, startSec: segment.startSec, endSec: segment.endSec });
                }
            },
        });
        this.listenerSession = session;
        const ready = await session.start();
        if (!ready) {
            closed = true;
            await session.finish().catch(() => undefined);
            if (this.listenerSession === session) {
                this.listenerSession = null;
            }
            if (acquiredHere && this.pendingLease === lease) {
                await this.releasePendingLease();
            }
            return null;
        }
        // A session that has given up reports itself ended, so the listener
        // opens another.
        const watch = setInterval(() => {
            if (session.hasGivenUp) {
                clearInterval(watch);
                onEnded();
            }
        }, 1000);
        watch.unref();
        return {
            push: (pcm) => session.pushPcm(pcm),
            close: async () => {
                clearInterval(watch);
                closed = true;
                await session.finish();
                if (this.listenerSession === session) {
                    this.listenerSession = null;
                }
            },
        };
    }

    /**
     * An Amazon Transcribe session for the listener, with the meeting's own
     * language settings, mono, reading only final results. Opened in the
     * background, since a request is not answered until audio flows; a request
     * that fails reports the session ended. Metered like any other request.
     *
     * It uses the "LMA" custom vocabulary of its language (or of every
     * language option, with language identification) in place of the meeting's
     * own custom vocabulary, once it is READY (addressee-vocabulary.ts). While
     * one is still being created the session asks again every
     * PENDING_RECHECK_MS, and when it becomes READY ends itself, so the
     * listener reopens it with the vocabulary.
     */
    private openListenerTranscribe(onFinal: (result: HeardResult) => void, onEnded: () => void): ListeningSession {
        const queue = new PcmQueue();
        let bytes = 0;
        let closing = false;
        const sampleRate = this.sampleRate;
        const audio = async function* () {
            for await (const chunk of queue) {
                for (const frame of frameAudioChunk(chunk)) {
                    bytes += frame.length;
                    yield { AudioEvent: { AudioChunk: frame } };
                }
            }
        };
        let recheck: NodeJS.Timeout | null = null;
        const run = async (): Promise<void> => {
            let accepted = false;
            let redaction = false;
            let usedVocabulary = false;
            try {
                const { params, langCode, langOptions } = transcribeLanguageParams();
                const vocabularies = this.addresseeVocabularies;
                if (vocabularies) {
                    const languages = streamLanguages(langCode, langOptions);
                    const { ready, pending } = await vocabularies.resolve(languages);
                    const vocabulary = addresseeVocabularyParams(langCode, langOptions, ready);
                    if (vocabulary.VocabularyName || vocabulary.VocabularyNames) {
                        delete params.VocabularyName;
                        Object.assign(params, vocabulary);
                        usedVocabulary = true;
                        log.info(`[consent] listening with the LMA custom vocabulary (${languages.join(', ')})`);
                    } else if (pending && !closing) {
                        recheck = setInterval(() => {
                            void vocabularies.resolve(languages).then((next) => {
                                const now = addresseeVocabularyParams(langCode, langOptions, next.ready);
                                if ((now.VocabularyName || now.VocabularyNames) && !closing) {
                                    log.info('[consent] the LMA custom vocabulary is ready; reopening the listening session to use it');
                                    if (recheck) clearInterval(recheck);
                                    recheck = null;
                                    queue.end();
                                } else if (!next.pending && recheck) {
                                    clearInterval(recheck);
                                    recheck = null;
                                }
                            });
                        }, PENDING_RECHECK_MS);
                        recheck.unref();
                    }
                }
                redaction = Boolean(params.ContentRedactionType);
                const response = await this.transcribeClient.send(
                    new StartStreamTranscriptionCommand({
                        ...params,
                        AudioStream: audio(),
                        MediaSampleRateHertz: sampleRate,
                        MediaEncoding: 'pcm',
                    } as any),
                );
                accepted = true;
                for await (const event of response.TranscriptResultStream ?? []) {
                    for (const result of event.TranscriptEvent?.Transcript?.Results ?? []) {
                        if (result.IsPartial) {
                            continue;
                        }
                        const text = result.Alternatives?.[0]?.Transcript || '';
                        if (text) {
                            onFinal({ text, startSec: result.StartTime ?? 0, endSec: result.EndTime ?? result.StartTime ?? 0 });
                        }
                    }
                }
            } catch (error: any) {
                if (!closing) {
                    log.warn(`[consent] the Amazon Transcribe session listening for spoken replies failed: ${error?.message || error}`);
                }
                if (usedVocabulary && !accepted && !closing && /BadRequest/i.test(String(error?.name || ''))) {
                    // A request refused with the vocabulary: listen without one from
                    // now on, rather than fail every reopened session the same way.
                    // A throttle or network error says nothing about the vocabulary.
                    log.warn('[consent] listening without the LMA custom vocabulary from now on');
                    this.addresseeVocabularies = null;
                }
            } finally {
                if (recheck) clearInterval(recheck);
                recheck = null;
                queue.end();
                if (accepted) {
                    await meterTranscribeRequest(
                        kinesisStreamManager.currentCallId,
                        pcmSeconds(bytes, sampleRate, 1),
                        { redaction, channels: 1 },
                    ).catch(() => undefined);
                }
                if (!closing) {
                    onEnded();
                }
            }
        };
        const running = run();
        return {
            push: (pcm) => queue.push(pcm),
            close: async () => {
                closing = true;
                queue.end();
                await Promise.race([
                    running,
                    new Promise<void>((resolve) => setTimeout(resolve, 10_000).unref()),
                ]);
            },
        };
    }

    private async finishListenerSession(): Promise<void> {
        const session = this.listenerSession;
        this.listenerSession = null;
        if (session) {
            await session.finish().catch(() => undefined);
        }
    }

    /**
     * Runs `fn` after every MicroVM acquisition and release asked for before
     * it, so the consent listener and transcription never both acquire one,
     * and a MicroVM still being acquired is released rather than left running.
     */
    private withLeaseLock<T>(fn: () => Promise<T>): Promise<T> {
        const next = this.leaseLock.then(fn, fn);
        this.leaseLock = next.then(
            () => undefined,
            () => undefined,
        );
        return next;
    }

    /**
     * Releases a MicroVM acquired for listening that transcription did not
     * take over, once any acquisition under way has finished.
     */
    private releasePendingLease(): Promise<void> {
        return this.withLeaseLock(() => this.releasePendingLeaseNow());
    }

    private async releasePendingLeaseNow(): Promise<void> {
        const lease = this.pendingLease;
        this.pendingLease = null;
        if (!lease) {
            return;
        }
        if (this.listenerSession) {
            await this.finishListenerSession();
        }
        if (!lease.microvmId) {
            return; // ASR_DIRECT_ENDPOINT: nothing was launched
        }
        try {
            await releaseLease(lease.microvmId);
            log.info(`[ASR] released ASR MicroVM ${lease.microvmId}, which listened for spoken consent replies`);
        } catch (error: any) {
            log.error(`[ASR] error releasing MicroVM ${lease.microvmId}: ${error?.message || error}`);
        }
    }

    /**
     * The platform showed the VP itself as speaking, on a join that does not
     * report that through speakerChange (the Zoom Meeting SDK filters its own
     * name out). Nothing else follows from it: no participant was shown then,
     * which is all the steady-page check needs (RosterTimeline.steadySpeaker).
     */
    noteOwnIdentityShown(): void {
        this.rosterTimeline.record(this.rosterClockSeconds(), 'none');
    }

    /**
     * The platform shows `speaker` as the active speaker. `platformId` is the
     * platform's own id for them, from the same report, on the joins whose
     * platform gives one (Teams through Azure Communication Services, the Zoom
     * Meeting SDK); it is carried on the rows named after them.
     */
    async speakerChange(speaker: string, platformId?: string | null): Promise<void> {
        // Update global current speaker
        currentSpeaker = speaker;
        if (speaker && speaker !== 'none' && !isOwnIdentity(speaker, this.ownIdentities())) {
            currentParticipantSpeaker = speaker;
        }

        const timestamp = Date.now();
        details.speakers.push({ name: speaker, timestamp });
        this.rosterTimeline.record(this.rosterClockSeconds(), speaker, platformId);
        // Who is present, for the meeting consent flow's participant list.
        noteParticipantSeen(speaker);
        // Somebody other than the VP is speaking: the meeting is live (meeting-liveness.ts).
        if (speaker && speaker !== 'none' && !isOwnIdentity(speaker, this.ownIdentities())) {
            noteParticipantActivity('active speaker');
        }
        
        const formattedTime = this.formatTimestamp(timestamp);
        log.info(`[${formattedTime}] Speaker changed to: ${speaker}`);
    }

    // Wake phrase detection methods
    private detectWakePhrase(text: string): boolean {
        // Remove all punctuation and normalize whitespace
        // "Okay Alex" is how a recogniser writes the spoken "OK Alex"
        // (stop-request.ts foldWakeSpellings), so both sides are folded.
        const normalized = foldWakeSpellings(text.toLowerCase()
            .replace(/[,.\?!;:]/g, ' ')  // Replace punctuation with spaces
            .replace(/\s+/g, ' ')         // Normalize multiple spaces
            .trim());

        return this.wakePhrases.some(phrase => normalized.includes(foldWakeSpellings(phrase)));
    }

    private async handleWakePhraseDetected(detectionTime: number): Promise<void> {
        // Don't activate if already activated or if voice assistant not enabled.
        // A repeated wake phrase while activated has nothing to add here — the
        // assistant is already listening. The one intent it can carry, "stop
        // talking", is handled by its caller before this is reached.
        if (!voiceAssistant.isEnabled() || voiceAssistant.isActivated()) {
            return;
        }

        // Build context from recent transcript buffer
        const contextTranscript = this.transcriptBuffer
            .filter(t => t.timestamp >= detectionTime - 2000) // Include 2s before wake phrase
            .map(t => t.text)
            .join(' ');
        
        log.info(`🎤 Wake phrase detected — activating immediately with ${contextTranscript.length} characters of context`);
        // How long the session had been warming before the question was
        // complete: the time from the partial that first carried the wake
        // phrase (and started preConnect) to this finalized segment. 0 means
        // the wake phrase was first seen in the final, so nothing was warmed.
        log.info(`[wake] action=activate preconnect_lead_ms=${Math.max(0, Date.now() - detectionTime)}`);
        log.debug('🎤 Wake phrase context:', contextTranscript);
        
        // Activate voice assistant with context (connection already pre-warmed).
        // No duration: the provider applies the deployment's configured
        // VoiceAssistantActivationDuration, which a literal here would override.
        voiceAssistant.activate(undefined, contextTranscript);
    }

    // Utility methods for status
    isActive(): boolean {
        return this.isTranscribing;
    }

    getSessionInfo(): { isActive: boolean; startTime: number | null; sessionId?: string } {
        return {
            isActive: this.isTranscribing,
            startTime: this.startTime,
        };
    }

    // Method to handle transcription restart
    async restartTranscription(): Promise<void> {
        if (this.isTranscribing) {
            await this.stopTranscription();
            // Small delay before restart
            await new Promise(resolve => setTimeout(resolve, 1000));
        }
        await this.startTranscription();
    }

    // Captures meeting-only audio (meeting_audio.monitor) via a separate FFmpeg process.
    // Feeds audio to: (1) combined_audio sink for Transcribe, (2) voice assistant.
    // NOT the recording — see audioStream(), which tees it from combined_audio.
    // Uses separate process variables to avoid overwriting the transcription FFmpeg in audioStream().
    // Channel separation (meeting vs combined) prevents Nova from hearing its own voice.
    // On the two-channel stream audioStream() starts the fan-out itself, because
    // the same capture is also the participants' channel.
    private async writeAudio(transcribeResponse: any, stereo = false): Promise<void> {
        try {
            if (!stereo) {
                this.startMeetingAudioFanout();
            }

            // Keep processing while the meeting is active AND this session is
            // still current. reconnectRequested is set when Transcribe closes
            // the result stream server-side mid-meeting; exiting here lets the
            // session's Promise.all resolve so the retry loop can reconnect
            // (GitHub #292). The recording stream is NOT closed here — it spans
            // the whole meeting and is owned by startTranscription's loop.
            while (details.start && this.isTranscribing && !this.reconnectRequested) {
                await new Promise(resolve => setTimeout(resolve, 100)); // 100ms chunks
            }

            // End the Transcribe input stream for this session when done.
            try {
                await transcribeResponse.input_stream?.end_stream?.();
            } catch (error: any) {
                const msg = `End stream error: ${error.message}`;
                if (isLocalTest) {
                    log.info(msg + ' (non-fatal in local test)');
                } else {
                    log.error(msg);
                    throw error;
                }
            }

        } catch (error: any) {
            const msg = `Write audio error: ${error.message || error}`;
            if (isLocalTest) {
                log.info(msg + ' (non-fatal in local test)');
            } else {
                log.error(msg + ' (fatal in production)');
                throw error;
            }
        }
    }

    /**
     * Write the open participant partial (if any) as final. Returns its highest
     * EndTime on the transcript timeline, or 0 when nothing was open.
     */
    private async closeOpenPartial(): Promise<number> {
        const open = this.openPartials.close();
        if (!open) {
            return 0;
        }
        const text = open.result.Alternatives?.[0]?.Transcript || '';
        log.info(`🌐 Closing in-progress segment before its final arrives (${text.length} characters)`);
        log.debug(`🌐 In-progress segment text: "${text}"`);
        try {
            const end = await sendAddTranscriptSegment(open.speaker, open.result, open.timeOffsetSeconds);
            this.processTranscriptResult(open.result);
            return end;
        } catch (error) {
            log.error('Failed to close in-progress transcript segment:', error);
            return 0;
        }
    }

    /**
     * Where on the meeting timeline the audio being transcribed has reached, for
     * stamping a participant change as the platform reports it: the engine's
     * audio clock, or the audio sent to the current Transcribe request. Both are
     * the clock rows are timed on, so a row can be named by who was active
     * during it rather than when it was emitted.
     */
    private rosterClockSeconds(): number {
        if (this.meetingSession) {
            return this.meetingSession.audioSeconds;
        }
        const sent = pcmSeconds(this.sessionAudioBytes, this.sampleRate, this.sessionChannels);
        return Math.max(this.engineTimeBase, this.sessionClockBase + sent);
    }

    /**
     * The participant the platform showed for most of a span of the meeting
     * timeline, or undefined before anyone other than the VP was shown. Each
     * reported change is moved back by the platform's reporting lag.
     */
    rosterNameFor(startSec: number, endSec: number): string | undefined {
        return this.rosterTimeline.isEmpty
            ? undefined
            : this.rosterTimeline.speakerFor(startSec, endSec, rosterLagSeconds());
    }

    /**
     * Seconds of a span of the meeting timeline the platform showed each
     * participant for, with the same lag as rosterNameFor. Time before the
     * first report belongs to nobody, so it is never evidence for a voice.
     */
    rosterCoverageFor(startSec: number, endSec: number): Map<string, number> {
        return this.rosterTimeline.coverage(startSec, endSec, rosterLagSeconds());
    }

    /** Whether voice separation is on for this meeting; false until transcription has started. */
    get voiceSeparationOn(): boolean {
        return this.isTranscribing && this.voiceSeparation;
    }

    /**
     * The clock caption lines are stamped on (caption-runtime.ts): the one each
     * change of active speaker is recorded on, which is the one rows are timed on.
     */
    captionClockSeconds(): number {
        return this.rosterClockSeconds();
    }

    /** Every participant name the platform has shown as speaking, for spelling caption names the same way. */
    knownParticipantNames(): string[] {
        return this.rosterTimeline.knownNames();
    }

    /** Whether transcription has started, whether or not the meeting is paused from chat. */
    get transcribing(): boolean {
        return this.isTranscribing;
    }

    /**
     * Whether the meeting is being transcribed right now: transcription has
     * started and the meeting is not paused from chat. Key frames are only
     * sampled while this holds, so key frames cover what the transcript does.
     */
    get transcribingLive(): boolean {
        return this.isTranscribing && details.start;
    }

    /**
     * Current position on the transcript timeline, in seconds, so other
     * captures (key frames) carry times on the same clock as the segments.
     */
    timelineSeconds(): number {
        return this.transcriptClockSeconds();
    }

    /** Current position on the transcript timeline, in seconds, for whichever engine is running. */
    private transcriptClockSeconds(): number {
        if (this.meetingSession) {
            return this.meetingSession.audioSeconds;
        }
        if (this.transcribeClockStartMs === null) {
            return this.transcribeTimeOffsetSeconds;
        }
        return this.transcribeTimeOffsetSeconds + (Date.now() - this.transcribeClockStartMs) / 1000;
    }

    /**
     * Whether the assistant's spoken turns reach the transcript only through the
     * assistant's own text. On the MicroVM engine that is whenever no assistant
     * session is transcribing its voice; on Amazon Transcribe it is translator
     * mode, where the assistant's channel is not written (see
     * writesAssistantChannel) because it is transcribed in the wrong language.
     */
    private assistantTurnsNeedTranscript(): boolean {
        if (this.meetingSession) {
            return !this.agentSession || this.agentSession.hasGivenUp;
        }
        return details.meetingMode === 'translator';
    }

    private subscribeToAssistantTurns(): void {
        if (this.assistantTurnSubscription) {
            return;
        }
        agentSpeakingDetector.on('started', () => {
            this.agentSpeechStartedAt = this.transcriptClockSeconds();
        });
        this.assistantTurnSubscription = onAssistantTurn((text) => this.handleAssistantTurn(text));
    }

    /**
     * One finished assistant turn, written as the assistant's row when no ASR
     * source covers it. Its start and end are approximate: Nova's text can
     * finish before its audio has finished playing, so the row is placed by
     * the speaking detector's last start and the time the text arrived.
     */
    private handleAssistantTurn(text: string): void {
        if (!this.isTranscribing || !details.start || !this.assistantTurnsNeedTranscript()) {
            return;
        }
        const { start, end } = assistantRowSpan(
            this.transcriptClockSeconds(),
            this.agentSpeechStartedAt,
            this.lastAssistantRowEnd,
        );
        this.lastAssistantRowEnd = end;
        this.agentSpeechStartedAt = null;
        this.assistantRows += 1;
        const speaker = this.vpName();
        log.info(`🌐 Assistant turn written to the transcript (${start.toFixed(2)}-${end.toFixed(2)}s, ${text.length} characters)`);
        log.debug(`🌐 Assistant turn text: "${text}"`);
        this.trackSegmentSend(sendAsrTranscriptSegment({
            channel: LOCAL_CHANNEL,
            segmentId: `assistant-${this.assistantRows}-${start.toFixed(3)}`,
            startTime: start,
            endTime: end,
            transcript: text,
            isPartial: false,
            speaker,
        }).catch((error) => {
            log.error('Failed to send assistant turn to Kinesis:', error);
        }));
    }

    /** The VP's own names in the meeting roster. */
    private ownIdentities(): string[] {
        return [details.lmaIdentity || '', details.scribeIdentity || ''];
    }

    /** The name the assistant's rows are written under, on every engine. */
    private vpName(): string {
        return (details.lmaIdentity || details.scribeIdentity || 'LMA').trim();
    }

    /**
     * One result from the assistant's channel (ch_1), written as a LOCAL row
     * under the VP's name — the same shape as the MicroVM engine's assistant
     * session. It never reaches processTranscriptResult, so the assistant's
     * own words can never be read as a wake phrase or a stop request, and it
     * leaves the participants' speaker bookkeeping alone. Returns the row's
     * end on the meeting timeline, or 0 if nothing was written.
     */
    private handleAssistantChannelResult(result: any, sessionOffsetSeconds: number): number {
        if (!writesAssistantChannel(details.meetingMode)) {
            // Translator mode: the turn's exact text is written by
            // handleAssistantTurn instead.
            return 0;
        }
        const segment = assistantSegmentFromResult(result, sessionOffsetSeconds, this.vpName());
        if (!segment) {
            return 0;
        }
        this.trackSegmentSend(sendAsrTranscriptSegment(segment).catch((error) => {
            log.error('Failed to send assistant transcript to Kinesis:', error);
        }));
        return segment.endTime;
    }

    // Handle transcript events
    private async handleTranscriptEvents(transcribeResponse: any, stereo = false): Promise<void> {
        // The reconnect offset must stay CONSTANT for the whole session and only
        // advance once, when this session ends (mirrors the WebSocket
        // transcriber). Transcribe's Item.StartTime/EndTime are already
        // monotonic WITHIN a session and only reset to 0 on a NEW request — so
        // advancing the field per-result (the previous behaviour) compounded the
        // offset on every event and pushed segment timestamps far past
        // wall-clock even with zero reconnects (GitHub #292).
        const sessionOffsetSeconds = this.transcribeTimeOffsetSeconds;
        // Highest absolute (offset-adjusted) segment EndTime seen this session;
        // seeds the next reconnect's offset. Starts at the session offset so a
        // session that produces nothing still carries the timeline forward.
        let observedMaxEndTime = sessionOffsetSeconds;
        // Result ids are per session, so nothing tracked from the last one applies.
        this.openPartials.reset();
        const closeOpenPartial = async (): Promise<void> => {
            const end = await this.closeOpenPartial();
            if (end > observedMaxEndTime) {
                observedMaxEndTime = end;
            }
        };
        try {
            // Process transcript results
            for await (const event of transcribeResponse.TranscriptResultStream ?? []) {
                if (!this.isTranscribing) {
                    break;
                }
                for (const result of event.TranscriptEvent?.Transcript?.Results ?? []) {
                    if (resultChannel(result, stereo) === 'assistant') {
                        const end = this.handleAssistantChannelResult(result, sessionOffsetSeconds);
                        if (end > observedMaxEndTime) {
                            observedMaxEndTime = end;
                        }
                        continue;
                    }
                    // The participants. On the two-channel stream this channel
                    // carries no assistant audio, so nothing on it is held back
                    // while the assistant speaks, and its rows are named after
                    // the latest participant rather than the VP.
                    const speaker = stereo ? currentParticipantSpeaker : currentSpeaker;
                    // Built before the consent flow reads the result, so a
                    // reply can be linked to the line it is written as. A
                    // result that cannot be built is still read for a reply.
                    let prepared: ReturnType<typeof prepareTranscriptSegments> | null = null;
                    let prepareError: unknown = null;
                    try {
                        prepared = prepareTranscriptSegments(speaker, result, sessionOffsetSeconds);
                    } catch (error) {
                        prepareError = error;
                    }
                    if (!result.IsPartial) {
                        // A spoken consent reply or objection. An objection
                        // stops capture at once; this result, its own words
                        // said while capture was on, still closes its row.
                        this.noteSpokenResult(result, sessionOffsetSeconds, speaker, prepared?.lines ?? []);
                    }
                    try {
                        if (!prepared) throw prepareError;
                        const segMaxEndTime = await sendPreparedTranscriptSegments(prepared);
                        if (segMaxEndTime > observedMaxEndTime) {
                            observedMaxEndTime = segMaxEndTime;
                        }
                        this.openPartials.noteSent(result, speaker, sessionOffsetSeconds);
                    } catch (error) {
                        log.error('Failed to send transcript to Kinesis:', error);
                    }

                    // Process all results (partial + final) for wake phrase pre-connect and activation
                    this.processTranscriptResult(result);
                }
            }

            // The TranscriptResultStream ended without throwing. If the meeting
            // is still live, Amazon Transcribe closed the session server-side
            // (idle / duration limit / transient close). Signal writeAudio to
            // stop its spin loop so this session's Promise.all resolves and the
            // retry loop reconnects instead of hanging with a dead pipe
            // (GitHub #292). Mirrors the WebSocket transcriber's clean-close
            // reconnect.
            if (this.isTranscribing && details.start) {
                log.info('Transcribe result stream closed server-side while meeting is live - requesting reconnect');
                this.reconnectRequested = true;
            }
        } catch (error: any) {
            // Classify errors as retryable (transient) vs fatal.
            // NOTE: 'non-retryable streaming request' means the Transcribe service explicitly
            // told us not to retry — it must NOT be listed here as retryable.
            const isRetryableError =
                error.code === 'ERR_STREAM_PREMATURE_CLOSE' ||
                error.message?.includes('stream is too big') ||
                error.message?.includes('has expired') ||
                error.message?.includes('http2 request did not get a response');

            if (isLocalTest) {
                if (error.code === 'ERR_STREAM_PREMATURE_CLOSE') {
                    log.info('Transcribe stream closed prematurely (non-fatal in local test) - meeting will continue');
                } else if (error.name === 'AccessDeniedException') {
                    log.info('Transcribe permission denied (non-fatal in local test) - meeting will continue without transcription');
                } else {
                    log.info('Handle transcript events error (non-fatal in local test):', error.message || error);
                }
            } else if (isRetryableError) {
                // Retryable errors - throw to trigger retry loop in startTranscription()
                // but don't let them become uncaught exceptions
                log.error(`Handle transcript events error (retryable): ${error.message || error}`);
                throw error;
            } else {
                // Non-retryable errors - throw to trigger retry/exit
                log.error('Handle transcript events error (fatal in production):', error.message || error);
                throw error;
            }
        } finally {
            // An ended session will never finalise a row it left open, whether
            // it closed cleanly or failed. Before the offset below moves on.
            if (this.isTranscribing) {
                await closeOpenPartial();
            }
            // Advance the cumulative offset exactly ONCE, as this session ends,
            // so the next session's timestamps continue the meeting timeline
            // instead of restarting at 0. Runs on both clean close and (re)throw.
            // It covers all the audio the session was sent, not just its last
            // word: participant changes are stamped on that clock
            // (rosterClockSeconds), and a next session starting earlier would
            // be named from changes stamped after it.
            const sentSeconds = pcmSeconds(this.sessionAudioBytes, this.sampleRate, this.sessionChannels);
            observedMaxEndTime = Math.max(observedMaxEndTime, sessionOffsetSeconds + sentSeconds);
            if (observedMaxEndTime > this.transcribeTimeOffsetSeconds) {
                this.transcribeTimeOffsetSeconds = observedMaxEndTime;
            }
        }
    }
}

// Export singleton instance
export const transcriptionService = new TranscriptionService();
