/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting consent API as the Virtual Participant calls it: the AppSync
 * operations of docs/meeting-consent.md, signed with the task's role, which the
 * meeting consent resolver treats as a backend role.
 *
 * Every mutation answers with the whole record, which is what the flow
 * decides from; `ConsentRecord` is the part of it the flow reads.
 */
import { createSignedFetcher } from 'aws-sigv4-fetch';
import { createLogger } from './logger.js';

const log = createLogger('consent-api');

export interface ConsentEvent {
    EventId?: string | null;
    ParticipantName?: string | null;
    Decision?: string | null;
    Source?: string | null;
    Text?: string | null;
    OccurredAt?: string | null;
    /** What heard a reply said aloud. Not selected in the VP's answers (an older API has no such field). */
    Signals?: string[] | null;
}

export interface ConsentEvidenceEntry {
    EvidenceId?: string | null;
    S3Key?: string | null;
    /** The event the image was taken for, when it named one that is on the record. */
    EventId?: string | null;
}

export interface ConsentRecord {
    Mode?: string | null;
    Rule?: string | null;
    Status?: string | null;
    CaptureAllowed?: boolean | null;
    NoticeText?: string | null;
    NoticePostedAt?: string | null;
    Participants?: string[] | null;
    Events?: ConsentEvent[] | null;
    Attestation?: { AttestedBy?: string | null } | null;
    Evidence?: ConsentEvidenceEntry[] | null;
    StatusHistory?: Array<{ Status?: string | null; Reason?: string | null }> | null;
    Version?: number | null;
}

export interface ConsentSettingsView {
    Mode?: string | null;
    Rule?: string | null;
    ConsentPhrases?: string[] | null;
    ObjectionPhrases?: string[] | null;
    AllowPerMeetingOverride?: boolean | null;
    KeepEvidenceScreenshots?: boolean | null;
}

export interface ConsentState {
    record: ConsentRecord | null;
    captureAllowed: boolean;
    settings: ConsentSettingsView | null;
}

export interface StartConsentInput {
    Mode?: string;
    Rule?: string;
    LmaUser?: string;
    MeetingName?: string;
    /** This VP records the meeting's video: the notice ends with the deployment's video sentence. */
    IncludesVideo?: boolean;
}

/** Where a reply was read: typed in the meeting chat, or said aloud and heard. */
export type ReplySource = 'chat' | 'voice';

/**
 * What heard a reply said aloud: `listening`, the VP's own speech recognition
 * (its listening session while consent is awaited, the transcription once the
 * meeting is captured); `captions`, the meeting platform's live captions.
 */
export type ReplySignal = 'listening' | 'captions';

export interface RecordEventInput {
    ParticipantName: string;
    Decision: 'consent' | 'objection';
    Text?: string;
    OccurredAt?: string;
    /** `chat` when omitted. */
    Source?: ReplySource;
    /**
     * The transcript speaker who gave the reply, as the VP wrote them:
     * - a reply said aloud (basis `same_segment`, the default): the
     *   transcript line it was read from. The resolver stores it when the
     *   line's speaker is the reply's participant.
     * - a chat reply (basis `platform_identity`): the speaker most recently
     *   written with the chat sender's platform participant id
     *   (platform-speakers.ts), and that id.
     * Not read back: the VP selects no link in its answers, so it works with an
     * API that has none.
     */
    SpeakerLink?: SpeakerLinkInput;
    /** For a reply said aloud: the signals that heard it. */
    Signals?: ReplySignal[];
    /**
     * Adds `Signals` to this spoken reply already on the record (same
     * participant and decision) instead of recording another. Sent when the
     * second signal hears a reply the first one already recorded.
     */
    ConfirmsEventId?: string;
    /**
     * With ConfirmsEventId: the listening session named a different speaker
     * than the captions; ParticipantName is the one the captions name.
     */
    ListeningSpeakerDiffered?: boolean;
}

export type SpeakerLinkInput =
    | { Basis?: 'same_segment'; SegmentId: string; Channel: string; Speaker: string }
    | { Basis: 'platform_identity'; PlatformParticipantId: string; Channel: string; Speaker: string };

/**
 * A typed reply's message as the VP read it, stored with the chat screenshot
 * taken for it: who sent it and what it said, the platform's id and time for
 * it where it gives them, when the VP read it, and the page element it was
 * found in (or an SDK's message) as a SHA-256 and a bounded snippet.
 */
export interface ChatMessageEvidence {
    Sender: string;
    Text: string;
    MessageId?: string;
    PlatformTime?: string;
    ReceivedAt: string;
    /** "page" (the message's element), "sdk" (the SDK's message) or "none". */
    SnippetSource: 'page' | 'sdk' | 'none';
    SnippetSha256?: string;
    Snippet?: string;
    /** The length of what was hashed, of which Snippet is the start. */
    SnippetLength?: number;
}

export interface AddEvidenceInput {
    S3Key: string;
    CapturedAt: string;
    Note?: string;
    /** The event on the record the image was taken for (the resolver drops one it does not hold). */
    EventId?: string;
    /** The names this VP is shown under in the meeting; a message under one is LMA's own. */
    OwnNames?: string[];
    /** For a typed reply's chat screenshot: the message it was taken for. */
    ChatMessage?: ChatMessageEvidence;
}

/** What the flow needs from the API; a test supplies its own. */
export interface ConsentApi {
    start(input: StartConsentInput): Promise<ConsentRecord | null>;
    get(): Promise<ConsentState>;
    recordNotice(text: string): Promise<ConsentRecord | null>;
    setParticipants(names: string[]): Promise<ConsentRecord | null>;
    recordEvent(input: RecordEventInput): Promise<ConsentRecord | null>;
    addEvidence(input: AddEvidenceInput): Promise<ConsentRecord | null>;
    /** Asks for the vision-model check of one image; see docs/meeting-consent.md. */
    verifyEvidence(evidenceId: string): Promise<void>;
    /**
     * The sentences a notice's {retention} is filled with (getMeetingConsentDefaults'
     * RetentionText), or empty when the API gives none.
     */
    retentionText?(): Promise<string>;
}

/** A GraphQL error the resolver answered with: the request was understood and refused. */
export class ConsentApiError extends Error {
    constructor(
        message: string,
        readonly errorType: string,
    ) {
        super(message);
        this.name = 'ConsentApiError';
    }

    /**
     * The resolver refused the mode or rule asked for: the deployment does not
     * allow it, or the meeting's consent is already under way in another mode.
     * Matched on the refusals' own words, since an answer to retry ("try
     * again") must never be taken for one.
     */
    get choiceRefused(): boolean {
        return (
            !this.meetingNotCreatedYet &&
            !/try again/i.test(this.message) &&
            /does not allow a meeting|already under way|must be one of/i.test(this.message)
        );
    }

    /** The meeting row is not there yet: its START event is still being processed. */
    get meetingNotCreatedYet(): boolean {
        // The resolver's answer to a backend role for a CallId with no row.
        return /^no meeting\b/i.test(this.message.trim());
    }
}

/** The record's fields, selected in full by every write (docs/meeting-consent.md). */
export const CONSENT_RECORD_FIELDS = `
    Mode Rule Status CaptureAllowed NoticeText NoticePostedAt
    Notices { Channel Text PostedAt PostedBy }
    Participants ParticipantsSeen
    Events { EventId ParticipantName Decision Source Text OccurredAt RecordedAt RecordedBy }
    Attestation { AttestedBy Method Statement AttestedAt RecordedBy }
    Evidence { EvidenceId Kind S3Key CapturedAt AddedAt Note EventId }
    StatusHistory { Status CaptureAllowed At Reason }
    StartedAt StartedBy UpdatedAt Version`;

const UPDATE_SELECTION = `{ CallId Owner SharedWith Consent { ${CONSENT_RECORD_FIELDS} } }`;

type GraphqlSender = (query: string, variables: Record<string, unknown>) => Promise<Record<string, unknown>>;

/**
 * How long one request may take. The flow sends its writes and reads one after
 * another, so a request that hangs would hold up every later one (the release
 * after an attestation among them); a timeout turns it into a failure the flow
 * retries. Above the 30 seconds AppSync allows a resolver, plus the network.
 */
export const CONSENT_API_TIMEOUT_MS = 35_000;

/** Sends one signed GraphQL request; throws ConsentApiError for an answered error. */
export function signedGraphqlSender(endpoint: string, region: string, timeoutMs = CONSENT_API_TIMEOUT_MS): GraphqlSender {
    const signedFetch = createSignedFetcher({ service: 'appsync', region });
    return async (query, variables) => {
        const response = await signedFetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ query, variables }),
            signal: AbortSignal.timeout(timeoutMs),
        });
        if (!response.ok) {
            throw new Error(`the consent API answered HTTP ${response.status}`);
        }
        const body = (await response.json()) as { data?: Record<string, unknown>; errors?: Array<{ message?: string; errorType?: string }> };
        if (body.errors && body.errors.length > 0) {
            const first = body.errors[0];
            throw new ConsentApiError(first.message || 'the consent API refused the request', first.errorType || '');
        }
        return body.data || {};
    };
}

export interface ConsentApiOptions {
    /**
     * The Virtual Participant's own id, sent when it lists who is present, so a
     * consent given in advance through its consent link is counted for the
     * meeting it created (docs/meeting-consent.md#consent-given-in-advance).
     */
    virtualParticipantId?: string;
}

export function createConsentApi(callId: string, send: GraphqlSender, options: ConsentApiOptions = {}): ConsentApi {
    const mutate = async (field: string, inputType: string, input: Record<string, unknown>): Promise<ConsentRecord | null> => {
        const query = `mutation Consent($input: ${inputType}!) { ${field}(input: $input) ${UPDATE_SELECTION} }`;
        const data = await send(query, { input: { CallId: callId, ...input } });
        const update = data[field] as { Consent?: ConsentRecord | null } | null | undefined;
        return update?.Consent ?? null;
    };
    return {
        start: (input) => mutate('startMeetingConsent', 'StartMeetingConsentInput', { ...input }),
        retentionText: async () => {
            try {
                const data = await send('query Retention { getMeetingConsentDefaults { RetentionText } }', {});
                const text = (data.getMeetingConsentDefaults as { RetentionText?: unknown } | null | undefined)?.RetentionText;
                return typeof text === 'string' ? text : '';
            } catch (error) {
                log.warn(`could not read the retention sentences; {retention} is left empty: ${String(error)}`);
                return '';
            }
        },
        get: async () => {
            const query = `query Consent($CallId: ID!) { getMeetingConsent(CallId: $CallId) {
                CallId CaptureAllowed Consent { ${CONSENT_RECORD_FIELDS} }
                Settings { Mode Rule ConsentPhrases ObjectionPhrases AllowPerMeetingOverride KeepEvidenceScreenshots } } }`;
            const data = await send(query, { CallId: callId });
            const state = (data.getMeetingConsent || {}) as {
                Consent?: ConsentRecord | null;
                CaptureAllowed?: boolean;
                Settings?: ConsentSettingsView | null;
            };
            return { record: state.Consent ?? null, captureAllowed: state.CaptureAllowed === true, settings: state.Settings ?? null };
        },
        recordNotice: (text) => mutate('recordMeetingConsentNotice', 'RecordMeetingConsentNoticeInput', { Channel: 'chat', Text: text }),
        setParticipants: async (names) => {
            const input: Record<string, unknown> = { Participants: names };
            if (options.virtualParticipantId) input.VirtualParticipantId = options.virtualParticipantId;
            try {
                return await mutate('setMeetingConsentParticipants', 'SetMeetingConsentParticipantsInput', input);
            } catch (error) {
                // An API from before consent given in advance refuses the field;
                // the list matters more than the id, so it is sent again without.
                if (!input.VirtualParticipantId || !(error instanceof ConsentApiError) || !/VirtualParticipantId/.test(error.message)) {
                    throw error;
                }
                log.warn('[consent] the consent API does not take the Virtual Participant id; the participants are listed without it');
                return mutate('setMeetingConsentParticipants', 'SetMeetingConsentParticipantsInput', { Participants: names });
            }
        },
        recordEvent: async (input) => {
            const event = { ...input, Source: input.Source ?? 'chat' };
            if (event.ConfirmsEventId) {
                // Only adds what heard a reply already recorded: an API that
                // does not take it is left as it is, never sent a second reply.
                try {
                    return await mutate('recordMeetingConsentEvent', 'RecordMeetingConsentEventInput', event);
                } catch (error) {
                    if (error instanceof ConsentApiError && /ConfirmsEventId|Signals|ListeningSpeakerDiffered/.test(error.message)) {
                        log.warn('[consent] the consent API does not take reply signals; the reply stays as recorded');
                        return null;
                    }
                    throw error;
                }
            }
            if (event.Signals) {
                try {
                    return await mutate('recordMeetingConsentEvent', 'RecordMeetingConsentEventInput', event);
                } catch (error) {
                    // An API from before reply signals refuses the field; the
                    // reply matters more than what heard it.
                    if (!(error instanceof ConsentApiError) || !/Signals/.test(error.message)) throw error;
                    log.warn('[consent] the consent API does not take reply signals; the reply is recorded without them');
                    delete event.Signals;
                }
            }
            try {
                return await mutate('recordMeetingConsentEvent', 'RecordMeetingConsentEventInput', event);
            } catch (error) {
                // An API from before speaker links refuses the field, and one
                // from before chat links refuses the chat link's fields. The
                // reply matters more than its link, so it is sent again without.
                if (!event.SpeakerLink || !(error instanceof ConsentApiError) || !/SpeakerLink|PlatformParticipantId|Basis/.test(error.message)) {
                    throw error;
                }
                log.warn('[consent] the consent API does not take a speaker link; the reply is recorded without it');
                const { SpeakerLink: _unused, ...withoutLink } = event;
                return mutate('recordMeetingConsentEvent', 'RecordMeetingConsentEventInput', withoutLink);
            }
        },
        addEvidence: async (input) => {
            try {
                return await mutate('addMeetingConsentEvidence', 'AddMeetingConsentEvidenceInput', { ...input, Kind: 'screenshot' });
            } catch (error) {
                // An API from before message evidence refuses the field; the
                // screenshot matters more than the message beside it.
                if (!input.ChatMessage || !(error instanceof ConsentApiError) || !/ChatMessage/.test(error.message)) throw error;
                // Also an API that refused the message's own fields: the reason is logged as given.
                log.warn(`[consent] the consent API refused the message evidence (${error.message.slice(0, 200)}); the screenshot is stored without it`);
                const { ChatMessage: _unused, ...withoutMessage } = input;
                return mutate('addMeetingConsentEvidence', 'AddMeetingConsentEvidenceInput', { ...withoutMessage, Kind: 'screenshot' });
            }
        },
        verifyEvidence: async (evidenceId) => {
            const query = `mutation Verify($input: VerifyMeetingConsentEvidenceInput!) {
                verifyMeetingConsentEvidence(input: $input) { CallId } }`;
            try {
                await send(query, { input: { CallId: callId, EvidenceId: evidenceId } });
            } catch (error) {
                // A check is supporting evidence; the meeting never waits on it.
                log.warn(`[consent] the evidence check of ${evidenceId} did not run: ${String(error)}`);
            }
        },
    };
}
