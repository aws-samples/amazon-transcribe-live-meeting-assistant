import { KinesisClient, PutRecordCommand } from '@aws-sdk/client-kinesis';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { NodeHttpHandler } from '@smithy/node-http-handler';
import { details } from './details.js';
import { buildDiarizedSegments, type TranscribeItem } from './transcribe-diarization.js';
import { SpeakerFusion } from './speaker-fusion.js';
import { CaptionNaming } from './caption-naming.js';
import { agendaStartFields, type VpAgenda } from './meeting-agenda.js';
import {
  meetingPlatformName,
  preparationStartFields,
  withParticipants,
  type MeetingParticipant,
  type VpPreparation,
} from './meeting-preparation.js';
import { createLogger } from './logger.js';
import { resultLanguageCode } from './transcribe-language.js';
import { MEETING_CHAT_CHANNEL, REMOTE_CHANNEL } from './channels.js';
import { notePlatformSpeaker, platformId } from './platform-speakers.js';
import type { AsrEngineName } from './asr-microvm-client.js';
import type { ChatAttachmentEvent } from './chat-attachments.js';

const log = createLogger('kinesis-stream');

/** Whether two participant lists are the same people, names and order. */
const sameParticipants = (a: MeetingParticipant[], b: MeetingParticipant[]): boolean =>
  JSON.stringify(a.map(({ name, email }) => [name || '', email])) ===
  JSON.stringify(b.map(({ name, email }) => [name || '', email]));

export interface TranscriptSegment {
  channel: string;
  segmentId: string;
  startTime: number;
  endTime: number;
  transcript: string;
  isPartial: boolean;
  speaker?: string;
  /**
   * The language Amazon Transcribe identified for the row (e.g. `es-US`), when
   * language identification is on, or the language the ASR MicroVM engine
   * identified from a final's text (microvmRowLanguageCode). Absent when neither
   * names one: Amazon Transcribe with a fixed language, and MicroVM partials and
   * short rows.
   */
  languageCode?: string;
}

/** A transcript line as it is stored on the meeting: its segment id, channel and speaker. */
export interface StoredLine {
  segmentId: string;
  channel: string;
  speaker: string;
}

/** The rows one Amazon Transcribe result is written as (prepareTranscriptSegments). */
export interface PreparedTranscriptSegments {
  /** The ADD_TRANSCRIPT_SEGMENT records, already on the meeting's timeline, without their tokens and times of sending. */
  records: any[];
  /** The highest EndTime among them; the time offset when there are none. */
  maxEndTime: number;
  /** Each record as the line it is stored as. */
  lines: StoredLine[];
}

/** The record's LanguageCode field, or nothing when the language is not known. */
const languageField = (code: string | undefined): { LanguageCode?: string } => (code ? { LanguageCode: code } : {});

/** The fields of an ADD_VIDEO_KEYFRAME event other than its envelope. */
export interface VideoKeyframeEvent {
  /** Sortable id: the timeline position in milliseconds, zero-padded, plus a suffix. */
  FrameId: string;
  /** Seconds on the transcript timeline (the clock of the segments' StartTime). */
  Timestamp: number;
  /** Seconds into the meeting's video recording, or null when there is none. */
  VideoOffset: number | null;
  /** HTTPS S3 URLs, in the same shape as the recording URLs. */
  ImageUrl: string;
  ThumbnailUrl: string;
  Width: number;
  Height: number;
  Source: 'VIRTUAL_PARTICIPANT';
  /** Whether the platform showed a screen share; null where it gives no signal. */
  ShareDetected: boolean | null;
  /** Fraction of the picture that differs from the previous key frame. */
  ChangeScore: number;
}

/**
 * How a meeting is transcribed, as stored on its meeting record next to its
 * capture source (Call.TranscriptionEngine, TranscriptionLanguage and
 * SpeakerSeparation; see docs/websocket-streaming-api.md#capture-context).
 */
export interface TranscriptionContext {
  TranscriptionEngine: 'TRANSCRIBE' | 'MICROVM_ASR';
  /** Amazon Transcribe's language setting; absent for the MicroVM, whose model sets it. */
  TranscriptionLanguage?: string;
  /** Only the meeting audio (REMOTE) is ever separated; the assistant's voice never is. */
  SpeakerSeparation: 'REMOTE' | 'NONE';
}

/** The transcription fields of a VP meeting's record for one engine. */
export const vpTranscriptionContext = (
  engine: AsrEngineName,
  diarize: boolean,
  languageCode: string,
): TranscriptionContext => ({
  TranscriptionEngine: engine === 'microvm' ? 'MICROVM_ASR' : 'TRANSCRIBE',
  ...(engine === 'transcribe' && languageCode ? { TranscriptionLanguage: languageCode } : {}),
  SpeakerSeparation: diarize ? 'REMOTE' : 'NONE',
});

// Local testing mode
const isLocalTest = process.env.LOCAL_TEST === 'true';

/**
 * Whether to emit per-result diagnostics.
 *
 * `DEBUG` is honoured because that is the habit for a local run; `LOG_LEVEL`
 * is what a deployment actually sets, through the stack's LogLevel parameter.
 * Gating only on the former meant the separation log could not be switched on
 * in a deployment at all -- which is the only place a real room's audio exists
 * to be diagnosed.
 *
 * Used only by the diarized path, which logs participant names and no
 * transcript text. The two `process.env.DEBUG` gates elsewhere in this file
 * are deliberately separate and keep their own condition.
 */
const diagnosticsOn = (): boolean =>
  Boolean(process.env.DEBUG) || (process.env.LOG_LEVEL || '').toUpperCase() === 'DEBUG';

class KinesisStreamManager {
  private kinesisClient: KinesisClient;
  private callId: string;

  /**
   * The agenda the VP was started or scheduled with, read from its row before
   * the meeting starts; see meeting-agenda.ts. Null when there is none.
   */
  private agenda: VpAgenda | null = null;

  setAgenda(agenda: VpAgenda | null): void {
    this.agenda = agenda;
  }

  /**
   * The meeting preparation (labels, audience, meeting context, checklist) the
   * VP was started or scheduled with, read with the agenda; see
   * meeting-preparation.ts. Null when there is none.
   */
  private preparation: VpPreparation | null = null;

  setPreparation(preparation: VpPreparation | null): void {
    this.preparation = preparation;
  }

  /**
   * Reads the participant list from the VP's row again, just before START:
   * its owner can change the list from the VP's page while the VP is joining,
   * after the startup read, and the meeting record does not exist yet to take
   * the change. Answers null when the list cannot be read. Unset (local runs),
   * the list read at startup is sent.
   */
  private participantReader: (() => Promise<MeetingParticipant[] | null>) | null = null;

  setParticipantReader(reader: (() => Promise<MeetingParticipant[] | null>) | null): void {
    this.participantReader = reader;
  }

  /** The longest START waits for that read before it keeps the list read at startup. */
  static readonly PARTICIPANT_READ_TIMEOUT_MS = 5000;

  private async refreshParticipants(): Promise<void> {
    if (!this.participantReader) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      const latest = await Promise.race([
        this.participantReader(),
        new Promise<null>((resolve) => {
          timer = setTimeout(() => resolve(null), KinesisStreamManager.PARTICIPANT_READ_TIMEOUT_MS);
        }),
      ]);
      if (latest === null) return;
      const before = this.preparation?.participants?.length ?? 0;
      this.preparation = withParticipants(this.preparation, latest);
      log.info(`Participant list read again before START: ${before} -> ${latest.length} people`);
    } catch (error) {
      log.warn(`Could not read the participant list again; keeping the one read at startup: ${error}`);
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  /**
   * After START: the meeting record is created a few seconds later, and until
   * it exists a change saved from the VP's page goes to the VP's row. So once
   * the record exists, the row's list is read once more and, if it changed
   * since the read before START while the meeting's list has not, put on the
   * meeting (updateCallParticipants).
   * From then on the page changes the meeting's list itself (its resolver
   * also writes the meeting when the record appears during its own write), so
   * no change is left on the row. Unset (local runs), nothing is done.
   */
  private participantSync: {
    /** The meeting record's participant list; null while there is no record (or it cannot be read). */
    readMeetingList: (callId: string) => Promise<MeetingParticipant[] | null>;
    writeMeetingList: (callId: string, participants: MeetingParticipant[]) => Promise<boolean>;
  } | null = null;

  setParticipantSync(sync: KinesisStreamManager['participantSync']): void {
    this.participantSync = sync;
  }

  /** How long, and how often, the record is looked for before the list is read once more. */
  static PARTICIPANT_SYNC_WAIT_MS = 60000;
  static PARTICIPANT_SYNC_POLL_MS = 3000;

  async syncParticipantsAfterStart(sent: MeetingParticipant[]): Promise<void> {
    const sync = this.participantSync;
    const reader = this.participantReader;
    if (!sync || !reader) return;
    const callId = this.callId;
    try {
      const deadline = Date.now() + KinesisStreamManager.PARTICIPANT_SYNC_WAIT_MS;
      let onMeeting = await sync.readMeetingList(callId);
      while (onMeeting === null && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, KinesisStreamManager.PARTICIPANT_SYNC_POLL_MS));
        onMeeting = await sync.readMeetingList(callId);
      }
      if (onMeeting === null) {
        log.warn('The meeting record did not appear; the participant list is not read again');
        return;
      }
      // A change made on the meeting's list since it was created is newer than
      // anything on the row, and is kept.
      if (!sameParticipants(onMeeting, sent)) return;
      const latest = await reader();
      if (latest === null || sameParticipants(latest, sent)) return;
      const written = await sync.writeMeetingList(callId, latest);
      log.info(
        written
          ? `Participant list changed while the meeting was created; put on the meeting (${latest.length} people)`
          : 'Participant list changed while the meeting was created, and could not be put on the meeting',
      );
    } catch (error) {
      log.warn(`Could not bring the participant list over to the meeting: ${error}`);
    }
  }

  /**
   * The engine, language and speaker separation the meeting is expected to be
   * transcribed with, stored on its record by the START event. Null leaves them
   * off the record.
   */
  private transcriptionContext: TranscriptionContext | null = null;

  setTranscriptionContext(context: TranscriptionContext | null): void {
    this.transcriptionContext = context;
  }

  /**
   * Whether this meeting's START event has been sent, which is what creates the
   * meeting record. Segments that do not come from the speech engines (the
   * meeting chat) wait for it, since there is nothing to add them to before.
   */
  private startSent = false;

  /**
   * The meeting's capture session this VP runs, and where the session starts
   * on the meeting's transcript timeline (see useSession). Session 1, at 0, for
   * every VP that was not rejoined.
   */
  private session = { number: 1, offsetSeconds: 0 };

  get meetingStarted(): boolean {
    return this.startSent;
  }

  /** The meeting's CallId, so other services (the ASR launcher lease) can key on it. */
  get currentCallId(): string {
    return this.callId;
  }
  private streamName: string;
  
  // Who the platform showed over a span of the meeting timeline, supplied by
  // the transcription service from its roster timeline (roster-timeline.ts).
  // Undefined, or no lookup at all, means nobody is known yet, and the name
  // the caller passed is used instead.
  private rosterLookup: ((absoluteStart: number, absoluteEnd: number) => string | undefined) | null = null;
  // Seconds of a span the platform actually showed each participant for, from
  // the same roster timeline: the evidence a voice label's vote is built from.
  // Unlike the lookup above it never guesses -- time before the platform's
  // first report belongs to nobody -- and with no source set there is none.
  private rosterCoverage:
    | ((absoluteStart: number, absoluteEnd: number) => Iterable<[string, number]>)
    | null = null;
  // Who the platform had shown without a change until a point of the
  // timeline, and since when (RosterTimeline.steadySpeaker).
  private rosterSteadySpeaker: ((absoluteEnd: number) => { name: string; sinceSec: number } | undefined) | null =
    null;
  // The platform's own id for the participant a row of speech is named after,
  // from the same roster timeline (RosterTimeline.platformIdFor). Only the
  // joins whose platform gives one with the active speaker set it.
  private platformIdLookup:
    | ((absoluteStart: number, absoluteEnd: number, speaker: string) => string | undefined)
    | null = null;
  // Whether to recover speaker turns from Transcribe's per-item labels. Off
  // unless the deployment's VP voice-separation switch is on.
  private diarize = false;
  // Which participant each Transcribe voice label is attributed to, and so
  // which rows it names (speaker-fusion.ts). Labels restart with every
  // Transcribe session, and each session has its own timeline offset, so a
  // new offset starts a new vote.
  private voiceLabels = new SpeakerFusion();
  private voiceLabelsOffset: number | null = null;
  // The same session's evidence from the platform's captions (caption-naming.ts).
  private captionNames = new CaptionNaming();

  constructor() {
    // In local test mode, explicitly use default provider which checks credentials file first
    // Otherwise use default credential chain (EC2 instance role in production)
    const clientConfig: any = {
      region: process.env.AWS_REGION || 'us-east-1',
    };
    
    if (isLocalTest) {
      log.info('Using AWS credentials from ~/.aws/credentials for Kinesis');
      // Default provider checks credentials file, then environment variables, then instance metadata
      clientConfig.credentials = defaultProvider();
    }
    
    // The Kinesis client sends HTTP/2 by default. The local deployment's
    // stand-in for the stream (AWS_ENDPOINT_URL_KINESIS, docs/local-deployment.md)
    // speaks HTTP/1.1, which PutRecord works over as well.
    if (process.env.AWS_ENDPOINT_URL_KINESIS) {
      clientConfig.requestHandler = new NodeHttpHandler();
    }

    this.kinesisClient = new KinesisClient(clientConfig);
    
    // Use  CallId format: meeting_name_with_timestamp
    const timestamp = new Date().toISOString().replace(/[:.]/g, '-').replace('T', '-').replace('Z', '');
    this.callId = `${details.invite.meetingName}-${timestamp}`;
    this.streamName = details.callDataStreamName;
    
    if (!this.streamName) {
      log.warn('CALL_DATA_STREAM_NAME not configured - Kinesis streaming disabled');
    }
  }

  /**
   * Writes one record. Errors are logged and swallowed, so a lost event never
   * ends the meeting -- except with `rethrow`, for a caller that has something
   * to undo when the record was not written (see sendVideoKeyframe).
   */
  private async sendRecord(record: any, { rethrow = false }: { rethrow?: boolean } = {}): Promise<void> {
    if (!this.streamName) {
      log.info('Kinesis streaming disabled - would send:', record.EventType);
      return;
    }

    try {
      const command = new PutRecordCommand({
        StreamName: this.streamName,
        Data: Buffer.from(JSON.stringify(record)),
        PartitionKey: this.callId,
      });

      const result = await this.kinesisClient.send(command);
      log.info(`Kinesis record sent: ${record.EventType}, SequenceNumber: ${result.SequenceNumber}`);
    } catch (error: any) {
      // Handle permission errors gracefully (like Python version)
      if (error.name === 'AccessDeniedException') {
        log.error(`Error sending ${record.EventType} event to Kinesis: ${error.message}`);
        if (isLocalTest) {
          log.info('Note: This is expected during local testing without proper IAM permissions');
        }
      } else {
      // nosemgrep: javascript.lang.security.audit.unsafe-formatstring.unsafe-formatstring -- ECMAScript template literals do not interpret util.format specifiers
        log.error(`Error sending ${record.EventType} event to Kinesis:`, error);
      }
      if (rethrow) throw error;
      // Don't throw error - continue execution like Python version
    }
  }

  async sendStartMeeting(): Promise<void> {
    await this.refreshParticipants();
    // Match Python kds.py format exactly
    const record: any = {
      EventType: 'START',
      CallId: this.callId,
      CustomerPhoneNumber: 'Virtual Participant',
      SystemPhoneNumber: 'LMA System',
      AgentId: details.lmaUser, // This will be used as owner by CallEventProcessor
      CreatedAt: new Date().toISOString(),
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
      // Created with the meeting, so it is there from the first event; nothing
      // is added when the VP has no agenda.
      ...agendaStartFields(this.agenda, details.lmaUser),
      ...preparationStartFields(this.preparation, details.lmaUser),
      CaptureSource: 'VIRTUAL_PARTICIPANT',
      // The platform joined, as the meeting record names it (Call.MeetingPlatform).
      ...(meetingPlatformName(details.invite.meetingPlatform)
        ? { MeetingPlatform: meetingPlatformName(details.invite.meetingPlatform) }
        : {}),
      ...(this.transcriptionContext ?? {}),
      ...this.sessionField(),
      // Names this VP, so the call event processor can end it when its rejoined
      // session cannot reopen the meeting (the transcript was deleted).
      ...(details.invite.virtualParticipantId ? { VirtualParticipantId: details.invite.virtualParticipantId } : {}),
    };

    await this.sendRecord(record);
    this.startSent = true;
    
    // Link CallId to VP record (matching Python kds.py behavior)
    const vpId = details.invite.virtualParticipantId;
    if (vpId) {
        try {
            await this.linkCallToVP(vpId, this.callId);
            log.info(`Linked CallId ${this.callId} to VP ${vpId}`);
        } catch (error) {
            log.warn(`Failed to link CallId to VP: ${error}`);
        }
        // Not awaited: it waits for the meeting record, which the call event
        // processor creates from this START.
        void this.syncParticipantsAfterStart(this.preparation?.participants ?? []);
    }
  }

  /**
   * Link the CallId onto the VP record.
   *
   * Delegates to the status manager so there is one implementation of this
   * write. It used to have its own: read the row's status, then send it back
   * with the CallId. That is a read-modify-write of a field this call does not
   * own, and unlike the equivalent at startup it runs here in the middle of the
   * VP's life — `startTranscription` calls it moments before `markActive`
   * reports ACTIVE, on the same code path — so losing that race put a
   * recording VP back to whatever the read had returned.
   *
   * The CallId is already linked before the meeting starts (see `index.ts`,
   * which calls `setCallId` with this same value). This remains as a
   * belt-and-braces write for a VP whose startup link did not happen.
   */
  private async linkCallToVP(vpId: string, callId: string): Promise<void> {
    if (!details.apiUrl) {
        log.warn('Warning: no LMA API endpoint, cannot link CallId');
        return;
    }
    const { createStatusManager } = await import('./status-manager.js');
    const linked = await createStatusManager(vpId).setCallId(callId);
    if (!linked) {
        throw new Error(`Failed to link CallId ${callId} to VP ${vpId}`);
    }
  }

  /**
   * UPDATE_CAPTURE_CONTEXT: the record's transcription fields again, for a
   * meeting transcribed by another engine than the one its START named (the
   * MicroVM could not be used and Amazon Transcribe took over).
   */
  async sendTranscriptionContext(context: TranscriptionContext): Promise<void> {
    this.transcriptionContext = context;
    const record: any = {
      EventType: 'UPDATE_CAPTURE_CONTEXT',
      CallId: this.callId,
      ...context,
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
    };
    await this.sendRecord(record);
  }

  /**
   * UPDATE_TRANSCRIPTION_PAUSE: transcription was paused or resumed with the
   * meeting chat commands (`LMA pause` / `LMA start`). The
   * call_event_processor stores it on the meeting record
   * (Call.TranscriptionPause), from which the meeting page says that, and since
   * when, the transcript is paused. `pausedBy` is the chat sender's display
   * name, when the platform shows one. See transcription-pause.ts.
   */
  async sendTranscriptionPause(paused: boolean, changedAt: string, pausedBy: string | null): Promise<void> {
    const record: any = {
      EventType: 'UPDATE_TRANSCRIPTION_PAUSE',
      CallId: this.callId,
      Paused: paused,
      ChangedAt: changedAt,
      ...(paused && pausedBy ? { PausedBy: pausedBy } : {}),
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
    };
    await this.sendRecord(record);
  }

  async sendEndMeeting(recordingUrl?: string): Promise<void> {
    // Match Python kds.py format exactly
    const record: any = {
      EventType: 'END',
      CallId: this.callId,
      CreatedAt: new Date().toISOString(),
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
      ...this.sessionField(),
    };

    await this.sendRecord(record);
  }

  async sendCallRecording(url: string): Promise<void> {
    // Match Python kds.py send_call_recording function
    const record: any = {
      EventType: 'ADD_S3_RECORDING_URL',
      CallId: this.callId,
      RecordingUrl: url,
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
      // The session the file was recorded in, stored with its link so the
      // meeting page plays it at the session's place on the transcript timeline.
      ...this.sessionField(),
    };

    await this.sendRecord(record);
    log.info(`Sent call recording event to Kinesis.`);
  }

  async sendCallVideoRecording(url: string): Promise<void> {
    // Parallel to sendCallRecording: ADD_S3_VIDEO_RECORDING_URL carries the
    // screen-recording .mp4 URL so the call_event_processor persists it on the
    // Call record's VideoRecordingUrl field (separate from the audio
    // RecordingUrl so the two never clobber each other).
    const record: any = {
      EventType: 'ADD_S3_VIDEO_RECORDING_URL',
      CallId: this.callId,
      VideoRecordingUrl: url,
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
      // The session the file was recorded in, stored with its link so the
      // meeting page plays it at the session's place on the transcript timeline.
      ...this.sessionField(),
    };

    await this.sendRecord(record);
    log.info(`Sent call video recording event to Kinesis.`);
  }

  /**
   * ADD_VIDEO_KEYFRAME: one key frame of the meeting display (see
   * keyframe-sampler.ts). The call_event_processor stores it on the meeting and
   * publishes it on the onAddVideoKeyframe subscription. Throws when the record
   * was not written, so the sampler can treat the frame as not saved.
   */
  async sendVideoKeyframe(frame: VideoKeyframeEvent): Promise<void> {
    const record: any = {
      EventType: 'ADD_VIDEO_KEYFRAME',
      CallId: this.callId,
      ...frame,
      CreatedAt: new Date().toISOString(),
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
    };
    await this.sendRecord(record, { rethrow: true });
  }

  /**
   * ADD_CHAT_ATTACHMENT: an image or file shared in the meeting chat, stored
   * beside the chat segment that carried it, or named when its content was not
   * stored (see chat-attachments.ts). The call_event_processor stores it on the
   * meeting and queues its AI title and summary.
   */
  async sendChatAttachment(attachment: ChatAttachmentEvent): Promise<void> {
    const record: any = {
      EventType: 'ADD_CHAT_ATTACHMENT',
      CallId: this.callId,
      ...attachment,
      CreatedAt: new Date().toISOString(),
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
    };
    await this.sendRecord(record);
  }

  // Returns the highest absolute segment EndTime (seconds) written by this call
  // so the caller can advance the cumulative reconnect offset. Returns
  // timeOffsetSeconds unchanged when nothing was written.
  async sendTranscriptSegment(speaker: string, transcriptResult: any, timeOffsetSeconds = 0): Promise<number> {
    return this.sendPreparedTranscriptSegments(
      this.prepareTranscriptSegments(speaker, transcriptResult, timeOffsetSeconds),
    );
  }

  /**
   * The rows one Amazon Transcribe result is written as, built now and sent by
   * sendPreparedTranscriptSegments. Building them is not repeatable (it feeds
   * the voice-label vote), so a caller that needs to know what will be written
   * -- the consent flow, linking a spoken reply to its line -- prepares the
   * result once and sends what it prepared.
   */
  prepareTranscriptSegments(speaker: string, transcriptResult: any, timeOffsetSeconds = 0): PreparedTranscriptSegments {
    log.info("Process speaker changes to identify segments within result");
    const segments = this.processTranscriptionResults(speaker, transcriptResult, timeOffsetSeconds);
    // Every row of a result is in the result's language.
    const language = languageField(resultLanguageCode(transcriptResult));
    let maxEndTime = timeOffsetSeconds;
    const records: any[] = [];

    for (const segment of Object.values(segments)) {
      const segEnd = (segment as any).EndTime;
      if (typeof segEnd === 'number' && segEnd > maxEndTime) {
        maxEndTime = segEnd;
      }
      const record: any = {
        EventType: 'ADD_TRANSCRIPT_SEGMENT',
        CallId: this.callId,
        Channel: REMOTE_CHANNEL,
        SegmentId: (segment as any).SegmentId,
        StartTime: (segment as any).StartTime !== null ? (segment as any).StartTime : 0,
        EndTime: (segment as any).EndTime !== null ? (segment as any).EndTime : 0,
        Transcript: (segment as any).Transcript,
        IsPartial: KinesisStreamManager.isPartialResult(transcriptResult),
        Sentiment: null,
        TranscriptEvent: null,
        Speaker: (segment as any).Speaker,
        ...language,
      };
      Object.assign(record, this.platformIdField(record.Channel, record.StartTime, record.EndTime, record.Speaker));
      records.push(this.onMeetingTimeline(record));
    }
    return {
      records,
      maxEndTime,
      lines: records.map((record) => ({
        segmentId: String(record.SegmentId),
        channel: String(record.Channel),
        speaker: String(record.Speaker ?? ''),
      })),
    };
  }

  /** Sends what prepareTranscriptSegments built; returns its highest EndTime, as sendTranscriptSegment does. */
  async sendPreparedTranscriptSegments(prepared: PreparedTranscriptSegments): Promise<number> {
    for (const record of prepared.records) {
      if (process.env.DEBUG) {
        // The platform participant id is not logged (platform-speakers.ts).
        const { PlatformParticipantId: _id, ...logged } = record;
        log.info(`Sending ADD_TRANSCRIPT_SEGMENT event to Kinesis. Segment:`, logged);
      }
      try {
        const now = new Date().toISOString();
        await this.sendRecord({
          ...record,
          CreatedAt: now,
          UpdatedAt: now,
          AccessToken: process.env.USER_ACCESS_TOKEN || '',
          IdToken: process.env.USER_ID_TOKEN || '',
          RefreshToken: process.env.USER_REFRESH_TOKEN || '',
        });
        KinesisStreamManager.notePlatformRow(record);
        log.info(`Sent ADD_TRANSCRIPT_SEGMENT event to Kinesis.`);
      } catch (error) {
        log.error(`Error sending ADD_TRANSCRIPT_SEGMENT event to Kinesis: ${error}`);
      }
    }
    return prepared.maxEndTime;
  }

  /**
   * One row from the MicroVM ASR engine. Unlike an Amazon Transcribe result, the
   * engine's rows arrive already segmented - one per utterance or speaker turn, with
   * an id a later final reuses to update the row in place - so nothing here has to
   * split on speaker changes; the caller supplies the finished speaker name.
   */
  async sendAsrTranscriptSegment(segment: TranscriptSegment): Promise<void> {
    const now = new Date().toISOString();
    const record: any = {
      EventType: 'ADD_TRANSCRIPT_SEGMENT',
      CallId: this.callId,
      Channel: segment.channel || REMOTE_CHANNEL,
      SegmentId: segment.segmentId,
      StartTime: segment.startTime,
      EndTime: segment.endTime,
      Transcript: segment.transcript,
      IsPartial: segment.isPartial,
      CreatedAt: now,
      UpdatedAt: now,
      Sentiment: null,
      TranscriptEvent: null,
      Speaker: segment.speaker,
      ...languageField(segment.languageCode),
      ...this.platformIdField(segment.channel || REMOTE_CHANNEL, segment.startTime, segment.endTime, segment.speaker),
      AccessToken: process.env.USER_ACCESS_TOKEN || '',
      IdToken: process.env.USER_ID_TOKEN || '',
      RefreshToken: process.env.USER_REFRESH_TOKEN || '',
    };
    await this.sendRecord(this.onMeetingTimeline(record));
    KinesisStreamManager.notePlatformRow(record);
  }

  /**
   * The row's `PlatformParticipantId` field: the platform's id for the
   * participant shown for most of the row, when that participant is the one
   * the row is named after (platformIdLookup). Only on the participants'
   * speech channel; empty for a chat row, an assistant row and a join that
   * gives no id. The ids are personal identifiers: stored on the segment
   * alone, never logged.
   */
  private platformIdField(
    channel: string,
    start: unknown,
    end: unknown,
    speaker: unknown,
  ): { PlatformParticipantId?: string } {
    if (!this.platformIdLookup || channel !== REMOTE_CHANNEL || typeof speaker !== 'string' || !speaker.trim()) {
      return {};
    }
    if (typeof start !== 'number' || typeof end !== 'number') return {};
    const id = platformId(this.platformIdLookup(start, end, speaker));
    return id ? { PlatformParticipantId: id } : {};
  }

  /** A final row of speech that carries a platform id, written: for linking a chat reply (platform-speakers.ts). */
  private static notePlatformRow(record: any): void {
    if (record.IsPartial !== false || !record.PlatformParticipantId) return;
    notePlatformSpeaker(record.PlatformParticipantId, String(record.Channel), String(record.Speaker ?? ''));
  }

  /**
   * One message from the meeting chat, as a final segment on the MEETING_CHAT
   * channel (see meeting-chat.ts, which builds it and decides whether to send
   * it). Its start and end are the one moment on the transcript timeline at
   * which the message was read.
   */
  async sendChatSegment(segment: TranscriptSegment): Promise<void> {
    await this.sendAsrTranscriptSegment({ ...segment, channel: MEETING_CHAT_CHANNEL, isPartial: false });
  }

  /**
   * Turn on recovery of speaker turns from Transcribe's per-item labels.
   *
   * Set once per meeting from the deployment's VP voice-separation switch, so
   * the two engines honour the same control: the on-demand engine reads it when
   * opening its session, and this path reads it here.
   */
  setDiarization(enabled: boolean): void {
    this.diarize = enabled === true;
    // Set once per meeting, so a new meeting starts with no label owners.
    this.voiceLabels = new SpeakerFusion();
    this.voiceLabelsOffset = null;
    this.captionNames = new CaptionNaming();
  }

  /**
   * Name rows after who the platform showed during their audio.
   *
   * The lookup is keyed on the meeting timeline -- Transcribe's item times plus
   * the session offset -- and the transcription service records each
   * participant change on that same clock at the moment the platform reports
   * it. Rows used to be named from changes stamped at the last word of
   * whichever result was in hand when the change was noticed, which lands a
   * partial's latency (most of a second) before the change and gave the
   * previous speaker's last words to the next one.
   */
  setRosterLookup(lookup: ((absoluteStart: number, absoluteEnd: number) => string | undefined) | null): void {
    this.rosterLookup = lookup;
  }

  /**
   * Where a row of speech's `PlatformParticipantId` comes from: the platform's
   * id for the participant shown for most of the row's span of the meeting
   * timeline, when that participant is the one the row is named after
   * (RosterTimeline.platformIdFor).
   */
  setPlatformIdLookup(
    lookup: ((absoluteStart: number, absoluteEnd: number, speaker: string) => string | undefined) | null,
  ): void {
    this.platformIdLookup = lookup;
  }

  /**
   * Where a voice label's evidence comes from: the seconds of a span of the
   * meeting timeline the platform showed each participant for, as the
   * on-demand engine's path counts it (RosterTimeline.coverage). Kept apart
   * from the roster lookup because that one names a row even where the
   * platform has shown nobody, and such a name must not prove a label.
   */
  setRosterCoverage(
    coverage: ((absoluteStart: number, absoluteEnd: number) => Iterable<[string, number]>) | null,
  ): void {
    this.rosterCoverage = coverage;
  }

  /**
   * Who the platform had shown without a change until a point of the meeting
   * timeline, and since when (RosterTimeline.steadySpeaker): for a voice
   * label's short run that the page held steadily on somebody else
   * (speaker-fusion.ts).
   */
  setRosterSteadySpeaker(
    lookup: ((absoluteEnd: number) => { name: string; sinceSec: number } | undefined) | null,
  ): void {
    this.rosterSteadySpeaker = lookup;
  }

  /**
   * The participant the platform held steadily over speech starting at
   * `absoluteStart` (SpeakerFusion.heldSteadily), judged against the voices
   * this engine session has heard. Only with voice separation on: without it
   * no voice is tracked, and a result the page held steadily is written as
   * one row under the page's name anyway.
   */
  pageHeldSteadily(
    absoluteStart: number,
    absoluteEnd: number,
    labels: Iterable<string | null | undefined>,
  ): string | undefined {
    if (!this.diarize || !this.rosterSteadySpeaker) return undefined;
    return this.voiceLabels.heldSteadily(absoluteStart, this.rosterSteadySpeaker(absoluteEnd), labels);
  }

  /**
   * Whether a result is still in progress.
   *
   * Derived once and shared, because the places that used to decide it
   * independently did not agree: the builder tested `=== true`, the record
   * written to Kinesis used `|| false`, and the resets used `!`. Any truthy
   * non-boolean therefore split a result as if it were final while every
   * resulting row was stamped in progress. The SDK deserialises this field to
   * a real boolean, so it was unreachable through Amazon Transcribe -- but a
   * property that holds "by construction" should not rest on a wire type.
   */
  private static isPartialResult(result: any): boolean {
    return Boolean(result?.IsPartial);
  }

  /**
   * A stable id for a result that arrived without one.
   *
   * Keyed on the result's own start time, falling back to the first timed
   * item's, because that is the one thing a partial and its final both carry:
   * a final repeats its partial's items, so the first item's time is the same,
   * while two different results start at different moments. Two requirements
   * have to hold at once -- a partial and its final must share an id, and two
   * different results must not -- and anything stateful fails one of them. A
   * counter makes every delivery unique, which orphans the partial; memoising
   * on the result object does not help either, because the SDK deserialises a
   * fresh object per TranscriptEvent, so a partial and its final are never the
   * same object.
   *
   * Two cases this does NOT cover, stated rather than claimed away. If
   * Transcribe re-decodes the leading word's timestamp between the partial and
   * the final, the two get different ids and the partial is orphaned. And if a
   * result carries no StartTime and no timed item at all, the anchor is 0, so
   * two such results in one session collide -- there is nothing in a result
   * with no times and no id that distinguishes it from another while still
   * matching its own final, so this is a limit of the fallback rather than a
   * choice between designs.
   *
   * Both need `ResultId` to be absent, and Transcribe always sends one, so
   * none of this is reachable through the service. The fallback exists so that
   * a result without an id still lands on a row of its own wherever it can,
   * because the failure mode of a colliding id is a meeting overwriting itself
   * onto one transcript row.
   */
  private static fallbackResultId(result: any, timeOffsetSeconds: number): string {
    const items = result?.Alternatives?.[0]?.Items ?? [];
    const firstTimed = items.find(
      (item: any) => item?.Type === 'pronunciation' && item.StartTime !== undefined,
    );
    const anchor = result?.StartTime ?? firstTimed?.StartTime ?? 0;
    return `vp-${timeOffsetSeconds}-${anchor}`;
  }

  /**
   * The rows for one Transcribe result: one per participant turn, and with
   * voice separation on, one per recovered voice turn within that.
   *
   * Every word is named after the participant the platform showed for most
   * of the word, and the result is cut where that changes. With voice
   * separation on, a voice label proven to one participant names its whole
   * run instead, and any other label is kept as a hint under the participant
   * it mostly coincides with (see speaker-fusion.ts).
   *
   * Segment ids are keyed on Transcribe's own `ResultId` plus the piece
   * index, NOT on the speaker name. That is what keeps a partial aligned with
   * its final: a partial is always one piece at index 0 and is cleanly
   * replaced by the final's first piece, while later pieces arrive as new
   * segments. Keying on anything derived from the name would rename the
   * segment between partial and final and orphan the partial, which would then
   * sit in the UI for ever marked in-progress.
   */
  private processTranscriptionResults(speakerName: string, result: any, timeOffsetSeconds = 0): any {
    const items: TranscribeItem[] = result.Alternatives?.[0]?.Items ?? [];
    // See fallbackResultId for what it is keyed on and what it does not cover.
    const resultId =
      result.ResultId ?? KinesisStreamManager.fallbackResultId(result, timeOffsetSeconds);
    if (this.voiceLabelsOffset !== timeOffsetSeconds) {
      this.voiceLabels = new SpeakerFusion();
      this.voiceLabelsOffset = timeOffsetSeconds;
      this.captionNames = new CaptionNaming();
    }
    const labels = this.voiceLabels;
    const captions = this.captionNames;
    const segments = buildDiarizedSegments(items, {
      resultId,
      timeOffsetSeconds,
      rosterNameFor: (start, end) => this.rosterLookup?.(start, end) ?? speakerName,
      // A piece is only ever named here when its run's label did not name the
      // whole run -- the label is unproven, or the page strongly contradicts
      // it on this run -- so the page names it, as on the on-demand engine's
      // path. Naming it through `attribute` instead would hand a contradicted
      // run's pieces straight back to the label's proven name.
      nameFor: this.diarize
        ? (roster, label) => labels.attributeByPage(label, roster).speaker
        : (roster) => roster,
      isPartial: KinesisStreamManager.isPartialResult(result),
      useLabels: this.diarize,
      // Once per labelled run: its evidence is what the platform actually
      // showed over the run's span, never a fallback name. On a three-person
      // Zoom standup one Transcribe label coincided with all three
      // participants, so a Transcribe label often never reaches the share
      // that lets it name a row, and its rows are then named by the platform.
      voiceName: this.diarize
        ? (label, start, end, text) => {
            const fused = labels.attribute({
              label,
              pageName: this.rosterLookup?.(start, end) ?? speakerName,
              coverage: this.rosterCoverage?.(start, end) ?? [],
              startSec: start,
              endSec: end,
              steadyPage: this.rosterSteadySpeaker?.(end),
            });
            // A voice the platform's captions name names the whole run
            // (caption-naming.ts); the run is evidence for that first.
            const attribution = captions.nameFinal(
              { label, text, startSec: start, endSec: end, rowId: `${resultId}-${label}-${start}` },
              fused,
            );
            return attribution.source === 'page' ? undefined : attribution.speaker;
          }
        : undefined,
    });

    if (diagnosticsOn()) {
      const names = Object.values(segments).map((segment) => segment.Speaker);
      log.info(
        `[DIARIZATION] result=${resultId} partial=${KinesisStreamManager.isPartialResult(result)} ` +
          `items=${items.length} segments=${names.length} speakers=${names.join(',')}`,
      );
    }
    return segments;
  }

  getCallId(): string {
    return this.callId;
  }

  /**
   * Run as capture session `number` of a rejoined meeting, which starts at
   * `offsetSeconds` on its transcript timeline (both read from the VP's row,
   * written by rejoinVirtualParticipant; docs/virtual-participant.md#rejoin).
   *
   * Everything inside the VP keeps its own clock, which starts at 0 as in any
   * meeting. The difference is made here, on the way out: every transcript
   * segment is moved by the offset, so it follows the earlier sessions' instead
   * of overlapping them, and its SegmentId is prefixed with the session, because
   * the ids the engines give restart with each run and a repeated id would
   * replace an earlier session's segment. START and END name the session (every
   * VP's, the first session's too), which is what lets the call event processor
   * reopen the meeting and tell this session's END from an earlier one's.
   *
   * Only before START, like useCallId; refused, and false returned, after it.
   */
  useSession(number: number, offsetSeconds: number): boolean {
    if (!Number.isInteger(number) || number < 1) return false;
    const offset = Number.isFinite(offsetSeconds) && offsetSeconds > 0 ? offsetSeconds : 0;
    if (this.startSent && (number !== this.session.number || offset !== this.session.offsetSeconds)) {
      log.warn(`[kinesis] Session not changed to ${number}: the meeting's START was already sent`);
      return false;
    }
    this.session = { number, offsetSeconds: offset };
    return true;
  }

  /** The meeting's capture session this VP runs (1 unless it was rejoined). */
  get sessionNumber(): number {
    return this.session.number;
  }

  /** Where this VP's session starts on the meeting's transcript timeline, in seconds. */
  get sessionOffsetSeconds(): number {
    return this.session.offsetSeconds;
  }

  /**
   * SessionNumber, for START and END: sent for the first session too, so that a
   * late END of session 1 is told apart once a rejoined session has started.
   * Also on the recording link events, where the call event processor stores
   * it as the link's session (Call.RecordingUrlSessions).
   */
  private sessionField(): { SessionNumber: number } {
    return { SessionNumber: this.session.number };
  }

  /**
   * A segment id as it is stored on the meeting: prefixed with the session from
   * session 2 on (see useSession). Anything that names a segment it sends --
   * a chat attachment naming its chat line -- names it this way.
   */
  meetingSegmentId(segmentId: string): string {
    return this.session.number <= 1 ? segmentId : `s${this.session.number}-${segmentId}`;
  }

  /** A time on this VP's own clock, moved onto the meeting's transcript timeline. */
  meetingSeconds(seconds: number): number {
    const value = Number(seconds) || 0;
    return this.session.number <= 1 ? value : value + this.session.offsetSeconds;
  }

  /** A transcript segment record moved onto the meeting's timeline (see useSession). */
  private onMeetingTimeline(record: any): any {
    if (this.session.number <= 1) return record;
    return {
      ...record,
      SegmentId: this.meetingSegmentId(record.SegmentId),
      StartTime: this.meetingSeconds(record.StartTime),
      EndTime: this.meetingSeconds(record.EndTime),
    };
  }

  /**
   * Use `callId` for every event of this meeting instead of the one generated
   * at construction: the CallId already on the VP's record (index.ts), so the
   * meeting record, its events and everything else the VP keys on the CallId
   * (recordings, metering, consent, the MCP tools) agree. Before this, a VP
   * whose record had a CallId sent its events under a second, generated one and
   * then wrote that one back to the record (#1149).
   *
   * Only before the meeting's START event: after it, the events already sent
   * name the other CallId, so the change is refused and false is returned.
   */
  useCallId(callId: string): boolean {
    const trimmed = (callId || '').trim();
    if (!trimmed) return false;
    if (this.startSent && trimmed !== this.callId) {
      log.warn(`[kinesis] CallId not changed to ${trimmed}: the meeting's START was already sent as ${this.callId}`);
      return false;
    }
    this.callId = trimmed;
    return true;
  }
}

// Export singleton instance
export const kinesisStreamManager = new KinesisStreamManager();

// Convenience functions for backward compatibility with LMA Python code
export const sendStartMeeting = () => kinesisStreamManager.sendStartMeeting();
export const sendEndMeeting = (recordingUrl?: string) => kinesisStreamManager.sendEndMeeting(recordingUrl);
export const sendAsrTranscriptSegment = (segment: TranscriptSegment) =>
  kinesisStreamManager.sendAsrTranscriptSegment(segment);
export const sendChatSegment = (segment: TranscriptSegment) => kinesisStreamManager.sendChatSegment(segment);
export const sendAddTranscriptSegment = (speaker: string, transcriptResult: any, timeOffsetSeconds = 0) =>
  kinesisStreamManager.sendTranscriptSegment(speaker, transcriptResult, timeOffsetSeconds);
export const prepareTranscriptSegments = (speaker: string, transcriptResult: any, timeOffsetSeconds = 0) =>
  kinesisStreamManager.prepareTranscriptSegments(speaker, transcriptResult, timeOffsetSeconds);
export const sendPreparedTranscriptSegments = (prepared: PreparedTranscriptSegments) =>
  kinesisStreamManager.sendPreparedTranscriptSegments(prepared);
/** A segment id as the meeting stores it (prefixed with the session from session 2 on). */
export const meetingSegmentId = (segmentId: string) => kinesisStreamManager.meetingSegmentId(segmentId);
export const sendCallRecording = (url: string) => kinesisStreamManager.sendCallRecording(url);
export const sendCallVideoRecording = (url: string) => kinesisStreamManager.sendCallVideoRecording(url);
