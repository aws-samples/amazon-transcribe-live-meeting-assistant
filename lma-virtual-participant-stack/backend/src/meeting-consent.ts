/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting consent flow of the Virtual Participant (docs/meeting-consent.md,
 * "Virtual Participant").
 *
 * The meeting's consent record, its rules and its API are the AI stack's: the
 * meeting consent resolver decides the record's status and whether the meeting
 * may be captured (`CaptureAllowed`), and this module acts on that answer. It
 * is a capture client that follows the steps that page lists:
 *
 * 1. Before joining, it works out the meeting's mode: the per-meeting choice
 *    stored on the VP's row when it was created, if the deployment allows it,
 *    or else the deployment's own (the Meeting Consent section of the
 *    configuration). With mode Off nothing below happens and the VP behaves
 *    exactly as it always has. An opt-in meeting, or one whose mode cannot be
 *    read, starts with capture withheld: the transcript, the audio recording,
 *    the voice assistant and the screen recording do not start.
 * 2. Once admitted (`attach`, called by each platform handler after its
 *    introduction), it creates the meeting record if transcription has not,
 *    starts the meeting's consent, posts the notice in the chat and records
 *    that it was posted.
 * 3. It keeps the participant list current (consent-roster.ts), reads each
 *    chat reply and each spoken reply that is consent or an objection
 *    (consent-matcher.ts) and records it, and every few seconds reads the
 *    record again, which is how an attestation or an objection entered on the
 *    meeting page reaches it. Spoken replies come from the transcription
 *    service while the meeting is captured, and from the consent listener
 *    (consent-listener.ts), which the flow runs while it withholds capture.
 * 4. It gates capture on `CaptureAllowed` in every answer, with the same switch
 *    the "LMA pause" and "LMA start" chat commands use (`details.start`), so
 *    starting later is the same path as resuming from a pause.
 * 5. When consent is granted, and on every objection, it keeps screenshots of
 *    the chat and the participant list as evidence, each stored against the
 *    event it was taken for, and asks for the check of the chat screenshot
 *    when that event is a reply typed in the chat (or no single reply).
 *
 * An objection read in the chat or heard stops capture at once, before
 * anything is written; a reply is otherwise only acted on through the record's answer, so
 * the VP and the record never disagree about whether the meeting is captured
 * for longer than one round trip. With Virtual Participant leaves after an
 * objection on, every new objection, whatever its source (the chat, speech, a
 * signed-in user in LMA, or a consent given in advance that was withdrawn),
 * ends with the same goodbye and leave, once.
 */
import { details, matchesChatCommand } from './details.js';
import {
    ConsentDecision,
    ConsentMode,
    ConsentRule,
    atLeastAsStrict,
    classifyChatReply,
    classifySpokenReply,
    isConsentMode,
    isConsentRule,
    isSpokenReplyCandidate,
    MAX_LOGGED_CANDIDATE_LENGTH,
    noticeChatMessages,
    normalizeParticipantName,
    normalizeReplyText,
    RETENTION_PLACEHOLDER,
    renderNotice,
    splitPhrases,
    strictness,
} from './consent-matcher.js';
import { ConsentRoster, UNIDENTIFIED_PARTICIPANT, onParticipantSeen } from './consent-roster.js';
import type { ChatMessageEvidence, ConsentApi, ConsentEvent, ConsentRecord, RecordEventInput, ReplySignal, ReplySource } from './consent-api.js';
import { ConsentApiError } from './consent-api.js';
import { consentEvidenceKey, EvidenceFocus, EvidenceShot } from './consent-evidence.js';
import { createHash } from 'crypto';
import { consentHelpActive, consentHelpLineFor, setConsentHelpActive } from './consent-help.js';
import { onSpokenUtterance, type UtteranceLine } from './spoken-replies.js';
import { platformId, platformSpeakerFor } from './platform-speakers.js';
import { createLogger } from './logger.js';
import type { LiveViewControl } from './live-view.js';

const log = createLogger('meeting-consent');

// ─── Settings ────────────────────────────────────────────────────────────────

export interface ConsentSettings {
    mode: ConsentMode;
    rule: ConsentRule;
    notifyNoticeText: string;
    optInNoticeText: string;
    /** Added to the notice when this VP records the meeting's video (Meeting Consent › videoNoticeText). */
    videoNoticeText: string;
    consentPhrases: string[];
    objectionPhrases: string[];
    allowPerMeetingOverride: boolean;
    leaveOnObjection: boolean;
    /** Whether replies said aloud are read too (docs/meeting-consent.md, "Spoken replies"). */
    readSpokenReplies: boolean;
    /**
     * With readSpokenReplies on, whether they are also read from the meeting's
     * live captions where the VP can turn them on (docs/meeting-consent.md,
     * "Replies read from the meeting's captions").
     */
    readCaptionReplies: boolean;
}

/**
 * The same values as lma_consent.DEFAULT_SETTINGS and the configuration
 * seeder's MeetingConsent.json, which consent-wiring.test.ts holds them to.
 */
export const DEFAULT_CONSENT_SETTINGS: ConsentSettings = {
    mode: 'off',
    rule: 'each_participant',
    notifyNoticeText:
        '{LMA_USER} is using Live Meeting Assistant to record and transcribe this meeting ({meeting}). ' +
        'If you do not agree, say so, and recording and transcription will stop.',
    optInNoticeText:
        '{LMA_USER} would like to record and transcribe this meeting ({meeting}) with Live Meeting Assistant. ' +
        'Nothing is recorded or transcribed until everyone has agreed.',
    videoNoticeText: 'Video of the meeting, including shared screens and any visible camera feeds, is also recorded.',
    consentPhrases: ['I consent', 'I agree', 'I accept'],
    objectionPhrases: [
        'I object',
        'I do not consent',
        "I don't consent",
        'I do not agree',
        "I don't agree",
        'do not record',
        "don't record",
        'stop recording',
    ],
    allowPerMeetingOverride: true,
    leaveOnObjection: false,
    readSpokenReplies: true,
    readCaptionReplies: true,
};

/**
 * The section's values over the defaults, as lma_consent.effective_settings
 * merges them: a value of the wrong type, or a mode or rule not in the lists,
 * is the default rather than trusted.
 */
export function effectiveConsentSettings(values: Record<string, unknown> | null | undefined): ConsentSettings {
    const v = values || {};
    const text = (key: string, fallback: string): string =>
        typeof v[key] === 'string' && (v[key] as string).trim() ? (v[key] as string) : fallback;
    const phrases = (key: string, fallback: string[]): string[] => {
        const list = splitPhrases(v[key]);
        return typeof v[key] === 'string' && list.length > 0 ? list : fallback;
    };
    return {
        mode: isConsentMode(v.mode) ? v.mode : DEFAULT_CONSENT_SETTINGS.mode,
        rule: isConsentRule(v.consentRule) ? v.consentRule : DEFAULT_CONSENT_SETTINGS.rule,
        notifyNoticeText: text('notifyNoticeText', DEFAULT_CONSENT_SETTINGS.notifyNoticeText),
        optInNoticeText: text('optInNoticeText', DEFAULT_CONSENT_SETTINGS.optInNoticeText),
        videoNoticeText: text('videoNoticeText', DEFAULT_CONSENT_SETTINGS.videoNoticeText).trim(),
        consentPhrases: phrases('consentPhrases', DEFAULT_CONSENT_SETTINGS.consentPhrases),
        objectionPhrases: phrases('objectionPhrases', DEFAULT_CONSENT_SETTINGS.objectionPhrases),
        allowPerMeetingOverride:
            typeof v.allowPerMeetingOverride === 'boolean' ? v.allowPerMeetingOverride : DEFAULT_CONSENT_SETTINGS.allowPerMeetingOverride,
        leaveOnObjection: typeof v.leaveOnObjection === 'boolean' ? v.leaveOnObjection : DEFAULT_CONSENT_SETTINGS.leaveOnObjection,
        readSpokenReplies:
            typeof v.readSpokenReplies === 'boolean' ? v.readSpokenReplies : DEFAULT_CONSENT_SETTINGS.readSpokenReplies,
        readCaptionReplies:
            typeof v.readCaptionReplies === 'boolean' ? v.readCaptionReplies : DEFAULT_CONSENT_SETTINGS.readCaptionReplies,
    };
}

/** The choice stored on the VP's row when it was created; empty means the deployment's. */
export interface VpConsentChoice {
    mode?: string | null;
    rule?: string | null;
}

/** `unknown`: the deployment's settings could not be read, so the mode is not known until the API answers. */
export type PlannedMode = ConsentMode | 'unknown';

export interface ConsentPlan {
    mode: PlannedMode;
    rule: ConsentRule | null;
    /** What to ask startMeetingConsent for; empty means the deployment's choice. */
    requested: { Mode?: ConsentMode; Rule?: ConsentRule };
}

/**
 * The mode this meeting will run in, worked out before joining.
 *
 * The resolver has the last word (it refuses a choice the deployment does not
 * allow, and the VP then starts with the deployment's), and this applies the
 * same rule ahead of it so the VP knows before joining whether to withhold
 * capture. Settings that could not be read leave the mode unknown unless the
 * meeting asked for opt-in, which nothing can make less strict.
 */
export function planConsent(choice: VpConsentChoice | null, settings: ConsentSettings | null): ConsentPlan {
    const askedMode = isConsentMode(choice?.mode) ? (choice?.mode as ConsentMode) : null;
    const askedRule = isConsentRule(choice?.rule) ? (choice?.rule as ConsentRule) : null;
    if (!settings) {
        if (askedMode === 'opt_in') {
            return { mode: 'opt_in', rule: askedRule, requested: { Mode: 'opt_in', ...(askedRule ? { Rule: askedRule } : {}) } };
        }
        return { mode: 'unknown', rule: null, requested: askedMode ? { Mode: askedMode } : {} };
    }
    if (!askedMode && !askedRule) {
        return { mode: settings.mode, rule: settings.mode === 'opt_in' ? settings.rule : null, requested: {} };
    }
    const mode = askedMode ?? settings.mode;
    const rule = mode === 'opt_in' ? askedRule ?? settings.rule : null;
    const permitted =
        settings.allowPerMeetingOverride ||
        atLeastAsStrict(strictness(mode, rule), strictness(settings.mode, settings.mode === 'opt_in' ? settings.rule : null));
    if (!permitted) {
        log.warn(
            `[consent] this meeting asked for ${mode}${rule ? ` (${rule})` : ''}, which the deployment does not allow; ` +
                `using the deployment's ${settings.mode}`,
        );
        return { mode: settings.mode, rule: settings.mode === 'opt_in' ? settings.rule : null, requested: {} };
    }
    return {
        mode,
        rule,
        requested: { Mode: mode, ...(mode === 'opt_in' && rule ? { Rule: rule } : {}) },
    };
}

// ─── What the flow drives ────────────────────────────────────────────────────

/** The capture switches: the transcript and recordings, and the screen recording. */
export interface CaptureControl {
    /** Whether the meeting is being captured now (`details.start`). */
    isOn(): boolean;
    /** Stops the transcript, the audio recording and the voice assistant's input. */
    hold(): void;
    /** Starts them again, or for the first time. */
    release(): void;
    startVideo(): Promise<void>;
    /** Stops the screen recording for the rest of the meeting, keeping what it recorded. */
    stopVideo(): Promise<void>;
    /**
     * Starts (true) or stops (false) listening for spoken replies while capture
     * is withheld (consent-listener.ts). Stopped before capture is released.
     */
    listen?(on: boolean): void;
}

/** What a platform handler gives the flow once it is in the meeting. */
export interface ConsentMeetingIo {
    /**
     * Posts messages in the meeting chat, as the introduction is posted.
     * Answers true only when every message was posted, false when any was not
     * (no chat input could be found, say). Never throws.
     */
    sendMessages(messages: string[]): Promise<boolean>;
    /** Screenshots of the chat and the participant list; see consent-evidence.ts. */
    screenshots?(focus?: EvidenceFocus): Promise<EvidenceShot[]>;
    /** The platform's participant list, VP left out, or null where it has none. */
    readRoster?(): Promise<string[] | null>;
    /** Leaves the meeting after an objection, when the deployment says to. */
    leave(objector: string): void;
    /**
     * The platform shows no chat sender (the Teams browser join outside the
     * light-meetings client), so a consent typed in the chat cannot be
     * attributed; one said aloud can. Where senders are shown, a message whose
     * sender could not be read is passed with a null sender, and a consent in
     * it is not recorded.
     */
    sendersHidden?: boolean;
    /** Whether the platform shows the chat as turned off for the VP now; posting there is not tried again. */
    chatTurnedOff?(): boolean;
}

export interface ConsentFlowDeps {
    capture: CaptureControl;
    /** The API for this meeting, or null where there is none (local test). */
    api: () => ConsentApi | null;
    /** Writes the VP's status detail line; null clears it. */
    setStatusDetail: (detail: string | null) => Promise<void>;
    /** Sends the meeting's START event, which creates the meeting record. */
    createMeeting: () => Promise<void>;
    /** Reports the VP as JOINED while it waits for consent in the meeting. */
    markJoined?: () => Promise<void>;
    upload: (key: string, body: Buffer) => Promise<void>;
    callId: () => string;
    /**
     * Whether this VP records the meeting's video (its Record meeting video
     * toggle). The notice then ends with the deployment's video sentence, as
     * posted and as recorded on the meeting's consent record.
     */
    videoRecorded?: () => boolean;
    lmaUser: string;
    meetingName: string;
    ownIdentities: string[];
    startMessages: () => string[];
    exitMessages: () => string[];
    clock?: () => number;
    sleep?: (ms: number) => Promise<void>;
    /** Runs `fn` every `ms`; answers a function that stops it. Off in tests. */
    every?: (fn: () => void, ms: number) => () => void;
    pollMs?: number;
    startAttempts?: number;
    startRetryMs?: number;
    noticeRepostMs?: number;
    /** Shortest wait after a join before the notice is posted again (3 s); tests shorten it. */
    noticeRepostMinMs?: number;
    /** How long after a notice that could not be posted it is tried again; 30 s by default. */
    noticeRetryMs?: number;
    /**
     * The VP's live view (live-view.ts). Held, with every viewer disconnected,
     * from the moment the VP is in the meeting while capture is withheld, and
     * allowed again whenever capture is. Before the VP is in the meeting it is
     * never held, so a join that needs help can be watched.
     */
    liveView?: LiveViewControl;
}

/**
 * Posted after every notice: how to reply, in the one form every route reads.
 * A reply said aloud counts only when addressed to LMA, and a typed one may be
 * addressed too, so both are given as "LMA, <phrase>". The notice texts carry
 * no reply instruction of their own; a customised one is posted as written
 * and this line follows it.
 */
export const REPLY_LINE = (consentPhrase: string, objectionPhrase: string): string =>
    `Type or say "LMA, ${consentPhrase}" or "LMA, ${objectionPhrase}".`;

/**
 * Posted after every notice where the platform shows no chat sender (the
 * Teams browser join outside the light-meetings client) and spoken replies
 * are read: a typed consent cannot be attributed there, one said aloud can.
 */
export const SPOKEN_REPLY_LINE = (consentPhrase: string, objectionPhrase: string): string =>
    `Say "LMA, ${consentPhrase}" or "LMA, ${objectionPhrase}".`;

/** The VP's detail line once the platform has turned the chat off for it. */
export const CHAT_OFF_DETAIL =
    'The meeting chat is turned off for the Virtual Participant, so it cannot post or read chat messages.';

/**
 * Added to the VP's detail line, while each participant's consent is awaited,
 * once the platform handler can no longer read the participant list (the
 * Teams browser join, when the chat did not come back after the People pane).
 */
export const PARTICIPANT_LIST_LOST_DETAIL =
    'The Virtual Participant can no longer read the participant list in this meeting, so it may not be able to confirm that everyone present has consented; ' +
    'to start recording in a meeting like this, use the owner-attests rule where the deployment allows it.';

/**
 * The VP's detail line in an opt-in meeting whose notice cannot be posted
 * because the platform turned the chat off for the VP. An opt-in meeting is
 * granted only once its notice is recorded as posted, and the VP has no other
 * way to post it: its voice assistant runs only once capture is allowed.
 */
export const NOTICE_CHAT_OFF_DETAIL =
    'Not recording: the consent notice could not be posted because the meeting chat is turned off for the Virtual Participant. ' +
    'An opt-in meeting is recorded only once its notice has been posted in the meeting.';

/**
 * The VP's detail line in an opt-in meeting once its attempts at posting the
 * notice are used up (MAX_NOTICE_ATTEMPTS); it is tried again when somebody joins.
 */
export const NOTICE_NOT_POSTED_DETAIL =
    'Not recording: the consent notice could not be posted in the meeting chat. ' +
    'An opt-in meeting is recorded only once its notice has been posted; it is posted again when somebody joins.';

/** The VP's detail line while an opt-in meeting's rule is met but its notice is not recorded as posted yet. */
export const NOTICE_PENDING_DETAIL = 'Waiting for consent: the consent notice has not been recorded as posted in the meeting yet.';

/** Posted after every notice where spoken replies are not read. */
export const CHAT_ONLY_REPLY_LINE = (consentPhrase: string, objectionPhrase: string, lmaUser: string): string =>
    `Type "LMA, ${consentPhrase}" or "LMA, ${objectionPhrase}" in this chat. ` +
    `An objection made out loud takes effect when ${lmaUser} records it in LMA.`;

/** Images kept per meeting by this flow; the record keeps 30. */
export const MAX_EVIDENCE_IMAGES = 24;

/**
 * Of MAX_EVIDENCE_IMAGES, the most taken for consents (one each, a typed reply's chat
 * screenshot or a spoken one's caption line), so the rest are always there for the
 * grant's participant list and for objections.
 */
export const MAX_CONSENT_REPLY_EVIDENCE_IMAGES = 18;

/** The names stored with each image as the VP's own; the resolver keeps 3. */
const MAX_OWN_NAMES = 3;

/**
 * What a platform's chat reader knows of one message beside its sender and
 * text, kept as evidence of a typed consent reply or objection. Each field is
 * absent where the platform does not give it: Chime gives no message id or
 * time, Webex no time.
 */
export interface ChatMessageMeta {
    /** The platform's id of the message (Meet's data-message-id, Zoom's, Teams' row id, the SDK's). */
    id?: string | null;
    /** The time the platform shows with the message, as it shows it ("4:17 AM"); an SDK message's own time as ISO 8601. */
    platformTime?: string | null;
    /** Where there is no page element to keep (an SDK's message event): its id, time, sender's name and text as the SDK gave them. */
    raw?: string | null;
}

/**
 * The fields of an SDK join's chat event kept in its evidence snippet: the
 * message's id and time, and its sender's display name and text. Nothing else
 * the event carries (a sender's or receiver's platform participant id) is kept.
 */
const SDK_CHAT_SNIPPET_FIELDS = ['id', 'time', 'senderName', 'text'] as const;

/**
 * An SDK chat event's time as an ISO 8601 timestamp where it is a number of
 * milliseconds (or seconds) since the epoch; any other value as given (Teams
 * through Azure Communication Services gives an ISO 8601 timestamp already).
 */
export function sdkChatTime(time: string | number | null | undefined): string | null {
    if (time == null || time === '') return null;
    const numeric = typeof time === 'number' ? time : /^\d+(\.\d+)?$/.test(time.trim()) ? Number(time) : NaN;
    if (Number.isFinite(numeric) && numeric > 0) {
        // Up to eleven digits is seconds, as some SDK payloads give.
        const date = new Date(numeric < 1e11 ? numeric * 1000 : numeric);
        if (!Number.isNaN(date.getTime())) return date.toISOString();
    }
    return String(time);
}

/**
 * The message meta of an SDK join's chat event: its id and time, and the
 * event's message fields (SDK_CHAT_SNIPPET_FIELDS) as JSON for the evidence
 * snippet where the reply's page element is not found.
 */
export function sdkChatMeta(
    id: string | number | null | undefined,
    time: string | number | null | undefined,
    event: unknown,
): ChatMessageMeta {
    let raw: string | null = null;
    if (event && typeof event === 'object') {
        const source = event as Record<string, unknown>;
        const kept: Record<string, string | number> = {};
        for (const field of SDK_CHAT_SNIPPET_FIELDS) {
            const value = source[field];
            if (typeof value === 'string' || typeof value === 'number') kept[field] = value;
        }
        raw = Object.keys(kept).length ? JSON.stringify(kept) : null;
    }
    return { id: id == null ? null : String(id), platformTime: sdkChatTime(time), raw: raw ? raw.slice(0, 16_000) : null };
}

/** The most of a reply's message element (or SDK message) stored as its snippet. */
export const MAX_MESSAGE_SNIPPET_LENGTH = 1_500;

/** One typed reply's evidence: the message as read, for its screenshot's record entry. */
interface ReplyMessage {
    sender: string;
    text: string;
    receivedAt: string;
    meta: ChatMessageMeta;
}

/** What a set of evidence screenshots is taken for. */
export interface EvidenceSubject {
    /** The event on the record they are for; stored with each image. */
    eventId?: string;
    /** The words of the typed reply they are for, scrolled into view before the chat's screenshot. */
    replyText?: string;
    /** The typed reply itself, kept with its chat screenshot as the message it was read from. */
    message?: ReplyMessage;
    /** One panel only (see EvidenceFocus.only). */
    only?: 'chat' | 'participants';
}

/**
 * The message evidence stored with one reply's chat screenshot: the message as
 * the VP read it, and the page element it was found in (outerHTML), as a
 * SHA-256 of what was read and its first MAX_MESSAGE_SNIPPET_LENGTH characters.
 * An SDK join keeps the SDK's message instead; a reply whose element was not
 * found keeps no snippet.
 */
export function chatMessageEvidence(message: ReplyMessage, html: string | null | undefined): ChatMessageEvidence {
    const source = html ? 'page' : message.meta.raw ? 'sdk' : 'none';
    const markup = html || message.meta.raw || '';
    return {
        Sender: message.sender.slice(0, 100),
        Text: message.text.slice(0, 500),
        ...(message.meta.id ? { MessageId: String(message.meta.id).slice(0, 200) } : {}),
        ...(message.meta.platformTime ? { PlatformTime: String(message.meta.platformTime).slice(0, 64) } : {}),
        ReceivedAt: message.receivedAt,
        SnippetSource: source,
        ...(markup
            ? {
                  SnippetSha256: createHash('sha256').update(markup, 'utf8').digest('hex'),
                  Snippet: markup.slice(0, MAX_MESSAGE_SNIPPET_LENGTH),
                  SnippetLength: markup.length,
              }
            : {}),
    };
}

/**
 * Whether evidence taken for `event` gets the chat-screenshot check: only a
 * reply typed in the chat appears there, or no single reply at all (the notice
 * posted, an attestation). A reply said aloud, entered in LMA or given in
 * advance is evidenced by its event instead.
 */
export function checkedForEvent(event: { Source?: string | null } | null | undefined): boolean {
    if (!event) return true;
    return !event.Source || event.Source === 'chat';
}

/** Reads of the VP row's consent choice before joining; the flow keeps trying after. */
const CHOICE_READ_ATTEMPTS = 3;

/** How long after joining a platform may take to report its first attendee count. */
const COUNT_GRACE_MS = 60_000;

/** Writes of one consent reply before it is given up on. */
const MAX_CONSENT_RECORD_ATTEMPTS = 20;

/** A reply repeated by the same sender within this long is one reply. */
const DUPLICATE_REPLY_MS = 5000;

/**
 * A newcomer whose own consent was read in the meeting chat within this long
 * before the attendee count rises is still present then: one who types a reply
 * at once is often read before the platform counts them. It counts only for a
 * sender never seen in the meeting before that reply, and at the first rise
 * after it only.
 */
// The longest a newcomer's chat consent is kept for the next rise of the count:
// the longest default interval between two readings (a minute, on the Teams
// browser join's People pane), with a margin. Where the handler reads the count
// more often, the window is that interval plus COUNT_LAG_MARGIN_MS instead
// (MeetingConsentFlow.creditWindowMs). A reading that comes later only means
// the consent is not credited, and the newcomer is counted at their next sighting.
export const RECENT_CONSENT_REPLY_MS = 75_000;

/** Added to the measured interval between readings of the count. */
export const COUNT_LAG_MARGIN_MS = 10_000;

/** Readings of the count measured to find the handler's interval between them. */
const COUNT_READINGS_MEASURED = 5;

/**
 * An objection that arrives by the other route (said aloud and typed in the
 * chat) within this long of one already acted on, while capture is still
 * stopped by it, is the same objection.
 */
const CROSS_SOURCE_OBJECTION_MS = 30_000;

/**
 * Attempts at posting one notice that could not be posted, the first included,
 * each NOTICE_RETRY_MS after the last: 40 attempts is about 20 minutes.
 */
export const MAX_NOTICE_ATTEMPTS = 40;

/** The wait before a notice that could not be posted is tried again. */
export const NOTICE_RETRY_MS = 30_000;

/** How long the notice posted before consent starts waits for the retention sentences. */
export const RETENTION_READ_MS = 5000;

/** How a reply's sender is recorded when the platform did not say. */
export const UNKNOWN_SENDER = 'Unidentified participant';

/** What can hear a reply said aloud, in the order an event lists them (lma_consent.REPLY_SIGNALS). */
export const REPLY_SIGNALS: readonly ReplySignal[] = ['listening', 'captions'];

/**
 * A reply heard by one signal and then by the other (LMA's listening and the
 * meeting's captions) within this long, from the same participant with the same
 * decision, is one reply: acted on when the first heard it, and recorded once,
 * with every signal that heard it.
 */
export const SIGNAL_MATCH_MS = 20_000;

/**
 * A reply heard by one signal under one name and by the other under another,
 * within this long and with the same decision and words, is one reply the two
 * signals attribute differently. It is the participant the captions name: the
 * captions show who spoke, while the listening session takes the speaker the
 * platform showed speaking, which lags.
 */
export const SPEAKER_DISAGREEMENT_MS = 10_000;

/**
 * While the captions are read, a consent heard by the listening session first
 * waits this long for the captions to name who said it before it is recorded,
 * so a consent is never credited to the speaker the listening session saw when
 * the captions name somebody else. An objection never waits.
 */
export const CAPTION_CONSENT_WAIT_MS = 4000;

/** A reply's words without the "LMA" it is addressed with, for comparing two readings of it. */
const replyCore = (text: string): string =>
    normalizeReplyText(text)
        .replace(/(^| )(?:l m a|lma)(?= |$)/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();

/** Whether two readings of a reply have the same words (one holds the other). */
const sameWords = (a: string | undefined, b: string): boolean => {
    const x = replyCore(a ?? '');
    const y = replyCore(b);
    return x.length > 0 && y.length > 0 && (x.includes(y) || y.includes(x));
};

/** An image of the caption line a spoken reply was read from, taken as it was read. */
export interface CaptionShot {
    image: Buffer;
    capturedAt: string;
}

/**
 * A spoken reply the flow acted on, kept for SIGNAL_MATCH_MS: who, what, which
 * signals heard it, and, once recorded, its event's id. Holds no text other
 * than the event's own (the reply's words as the first signal read them).
 */
interface HeardReply {
    key: string;
    decision: ConsentDecision;
    at: number;
    signals: Set<ReplySignal>;
    event: RecordEventInput;
    eventId?: string;
    /** How many signals the record holds for it, as far as the flow knows. */
    recordedSignals: number;
    /** The caption line's image, when the captions heard it. */
    shot?: Promise<CaptionShot | null>;
    shotQueued?: boolean;
    /** The name the captions showed for the speaker, when they heard it. */
    captionSpeaker?: string;
    /** The listening session named a different speaker than the captions. */
    listeningDiffered?: boolean;
    /** What the record holds for it, as far as the flow knows. */
    recordedName?: string;
    recordedDiffered?: boolean;
    /** The name it was first heard under. */
    firstName: string;
    /** Moved, before it was recorded, to a participant whose consent is already given. */
    alreadyGiven?: boolean;
}

/** The signals in `heard`, in REPLY_SIGNALS order. */
const orderedSignals = (heard: Set<ReplySignal>): ReplySignal[] => REPLY_SIGNALS.filter((signal) => heard.has(signal));

type VideoState = 'deferred' | 'live' | 'stopped';

export class MeetingConsentFlow {
    private readonly deps: ConsentFlowDeps;

    private readonly clock: () => number;

    private readonly sleep: (ms: number) => Promise<void>;

    readonly roster: ConsentRoster;

    plan: ConsentPlan = { mode: 'off', rule: null, requested: {} };

    settings: ConsentSettings = DEFAULT_CONSENT_SETTINGS;

    /** Whether the flow is withholding capture now. */
    held = false;
    /** Whether the live view is held; see ConsentFlowDeps.liveView. */
    liveViewHeld = false;
    /** The last hold or allow sent, so the next one follows it. */
    private liveViewSync: Promise<void> = Promise.resolve();

    private userPaused = false;

    private video: VideoState = 'live';

    private io: ConsentMeetingIo | null = null;

    private api: ConsentApi | null = null;

    private record: ConsentRecord | null = null;

    private started = false;

    private starting: Promise<boolean> | null = null;

    /** Whether a notice has been posted in the chat: the platform said every message of it was. */
    private noticePosted = false;

    /** A notice that could not be posted, to be tried again; null when none is waiting. */
    private noticeRetry: { notice: string; record: boolean; leadIn: string; attempts: number; lastAttemptAt: number } | null =
        null;

    /** A notice is being posted now, so another is not started alongside it. */
    private noticeInFlight = false;

    /** The notice's attempts were used up (MAX_NOTICE_ATTEMPTS) without it being posted. */
    private noticeGivenUp = false;

    /** The posted notice is being recorded on the meeting now. */
    private noticeRecording = false;

    /** How often, and when last, recordNoticeIfMissing has recorded the notice again. */
    private noticeRecordRetries = 0;

    private noticeRecordRetryAt = 0;

    /** A notice was to be recorded while another was being posted: that one is recorded once posted. */
    private noticeRecordWanted = false;

    /** What the last notice posted said, all its messages joined. */
    private postedNoticeText: string | null = null;

    /** What a notice rendered here fills {retention} with (loadRetentionText); empty until read. */
    private retentionText = '';

    /** The mode of the notice posted before consent started (see begin); null when none was. */
    private earlyNoticeMode: ConsentMode | null = null;

    /** The opt-in rule of that notice, which decides whether it carries the owner-attests line. */
    private earlyNoticeRule: ConsentRule | null = null;

    /** The platform showed the chat as turned off for the VP: nothing more is posted there. */
    private chatOff = false;

    /** The platform handler can no longer read the participant list (noteParticipantListLost). */
    private participantListLost = false;

    private stopped = false;

    private leaving = false;

    private readonly posted = new Set<string>();
    /** The attendees covered by a consent given in advance whom a posted line has named. */
    private readonly announcedAdvance = new Set<string>();

    private readonly pendingEvents: RecordEventInput[] = [];

    private readonly eventAttempts = new WeakMap<RecordEventInput, number>();

    private readonly objectionsInFlight = new Set<RecordEventInput>();

    private readonly handledObjections = new Set<string>();

    private readonly localDecisions = new Map<string, ConsentDecision>();

    /**
     * When each participant's own consent was last read in the meeting chat,
     * by normalized name, with the sender's name as shown. Each entry is used
     * at the first rise of the attendee count after it, and all are cleared
     * when the count falls, since who left is not known.
     */
    private readonly consentReadAt = new Map<string, { name: string; at: number }>();

    /** When the handler last reported the count, the latest COUNT_READINGS_MEASURED times. */
    private readonly countReadings: number[] = [];

    private readonly recentReplies = new Map<string, number>();

    /** The objections acted on lately, by participant and route; see CROSS_SOURCE_OBJECTION_MS. */
    private recentObjections: Array<{ key: string; source: ReplySource; at: number }> = [];

    /** Whether the flow has asked for spoken replies to be listened for. */
    private listening = false;

    /** Spoken replies acted on within SIGNAL_MATCH_MS, for the other signal to confirm. */
    private heardReplies: HeardReply[] = [];

    /** Whether the meeting's captions are on and being read (caption-runtime.ts sets it). */
    private captionsOn: () => boolean = () => false;

    /** Tells the flow how to know whether the captions are on now. */
    setCaptionsOn(on: () => boolean): void {
        this.captionsOn = () => {
            try {
                return on() && this.wantsCaptionReplies;
            } catch {
                return false;
            }
        };
    }

    private evidenceUsed = 0;
    /** Typed consents given a chat screenshot of their own; at most MAX_CONSENT_REPLY_EVIDENCE_IMAGES. */
    private consentRepliesImaged = 0;
    /** The participants (normalised names) whose latest typed consent gets a chat screenshot of its own. */
    private readonly repliesImaged = new Set<string>();

    private lastParticipants: string | null = null;

    private lastDetail: string | null | undefined;

    /** The detail last asked for, before CHAT_OFF_DETAIL is added to it. */
    private baseDetail: string | null | undefined;

    private lastNoticeAt = 0;

    private attachedAt = 0;

    private readChoice: (() => Promise<VpConsentChoice | null>) | null = null;

    /** The meeting's own choice has not been read yet; consent is not started until it is. */
    private choiceUnread = false;

    private settingsRead: ConsentSettings | null = null;

    /**
     * The Meeting Consent section's Keep evidence screenshots, as the consent
     * API answers it; null until read. The resolver deletes an image once its
     * check is stored when this is off, so an image that is not checked would
     * otherwise be kept: see captureEvidence.
     */
    private keepEvidenceScreenshots: boolean | null = null;

    private noticeRepostTimer: ReturnType<typeof setTimeout> | null = null;

    private rosterSyncTimer: ReturnType<typeof setTimeout> | null = null;

    private stopTimers: Array<() => void> = [];

    private apiChain: Promise<unknown> = Promise.resolve();

    private evidenceChain: Promise<unknown> = Promise.resolve();

    private videoChain: Promise<void> = Promise.resolve();

    private polling = false;

    /** Settled once the flow has started the meeting's consent (or given up for now); for tests. */
    begun: Promise<void> = Promise.resolve();

    constructor(deps: ConsentFlowDeps) {
        this.deps = deps;
        this.clock = deps.clock ?? Date.now;
        this.sleep = deps.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
        this.roster = new ConsentRoster(deps.ownIdentities, this.clock);
    }

    /** Whether this meeting runs a consent flow at all. */
    get active(): boolean {
        return (this.plan.mode !== 'off' || this.offChoicePending) && !this.stopped;
    }

    /**
     * The meeting chose Off in a deployment whose mode is not Off: capture runs
     * as usual, and the choice is put on the meeting's record (a consent record
     * in mode off), where the resolver checks it again and the meeting page
     * shows it. Nothing else of the flow runs while this is pending.
     */
    private offChoicePending = false;

    /**
     * Whether replies said aloud are read: only when the Meeting Consent
     * section was read and says so. A section that could not be read is not
     * taken to allow sending the meeting audio anywhere before consent.
     */
    get readsSpokenReplies(): boolean {
        return this.settingsRead?.readSpokenReplies === true;
    }

    /** Whether spoken replies are also read from the meeting's live captions, where the VP can turn them on. */
    get readsCaptionReplies(): boolean {
        return this.readsSpokenReplies && this.settingsRead?.readCaptionReplies === true;
    }

    /**
     * Whether this meeting's flow reads replies from the captions at all, so
     * the handler turns them on (caption-runtime.ts): a consent flow runs, and
     * reads spoken replies from the captions.
     */
    get usesCaptions(): boolean {
        return this.active && !this.offChoicePending && this.readsCaptionReplies;
    }

    /**
     * Whether caption lines are wanted now (the `accepting` of the caption
     * reader's consent consumer, consent-captions.ts): while this meeting runs
     * a consent flow, in the meeting, that reads replies from the captions,
     * captured or not. A line is only matched against the reply phrases there
     * and dropped unless it is a reply.
     */
    get wantsCaptionReplies(): boolean {
        if (!this.active || this.offChoicePending || !this.readsCaptionReplies || !this.io || this.stopped) return false;
        // As spoken replies are heard: by the listening session while consent
        // is awaited, and by the transcription while capturing, which a pause
        // from the chat stops.
        return this.held || !this.userPaused;
    }

    private get eachParticipant(): boolean {
        return this.plan.mode === 'opt_in' && this.plan.rule === 'each_participant';
    }

    /**
     * Before joining: decides the mode and, for an opt-in meeting or one whose
     * mode is unknown, withholds capture. Never throws.
     */
    async prepare(
        readChoice: () => Promise<VpConsentChoice | null>,
        readSection: () => Promise<Record<string, unknown> | null>,
    ): Promise<{ holdCapture: boolean; deferVideo: boolean }> {
        this.readChoice = readChoice;
        let choice: VpConsentChoice | null = null;
        this.choiceUnread = true;
        for (let attempt = 1; attempt <= CHOICE_READ_ATTEMPTS && this.choiceUnread; attempt += 1) {
            try {
                choice = await readChoice();
                this.choiceUnread = false;
            } catch (error) {
                log.warn(`[consent] could not read this meeting's consent choice (attempt ${attempt}): ${String(error)}`);
                if (attempt < CHOICE_READ_ATTEMPTS) await this.sleep(1000);
            }
        }
        let settings: ConsentSettings | null = null;
        try {
            settings = effectiveConsentSettings(await readSection());
            this.settings = settings;
        } catch (error) {
            log.warn(`[consent] could not read the Meeting Consent settings: ${String(error)}`);
        }
        this.settingsRead = settings;
        // A choice that could not be read may have been opt-in, which nothing
        // else can tell: the mode is unknown, and capture waits, until it is read.
        this.plan = this.choiceUnread ? { mode: 'unknown', rule: null, requested: {} } : planConsent(choice, settings);
        log.always(
            `[consent] mode=${this.plan.mode}${this.plan.rule ? ` rule=${this.plan.rule}` : ''}` +
                (Object.keys(this.plan.requested).length ? ' (chosen for this meeting)' : ''),
        );
        this.offChoicePending =
            this.plan.mode === 'off' && this.plan.requested.Mode === 'off' && !!settings && settings.mode !== 'off';
        if (!this.active) return { holdCapture: false, deferVideo: false };
        const hold = this.plan.mode === 'opt_in' || this.plan.mode === 'unknown';
        if (hold) {
            this.held = true;
            this.video = 'deferred';
            this.deps.capture.hold();
        }
        this.stopTimers.push(onParticipantSeen((name) => this.noteSpeaker(name)));
        this.stopTimers.push(onSpokenUtterance((heard) => void this.handleSpeech(heard.speaker, heard.text, heard.line)));
        return { holdCapture: hold, deferVideo: hold };
    }

    /** In the meeting: the handler's chat and screenshots. Starts the flow in the background. */
    attach(io: ConsentMeetingIo): void {
        if (!this.active || this.io) return;
        this.io = io;
        // In the meeting now: while capture is withheld, nobody watches it either.
        if (this.held) this.syncLiveView(false);
        if (!this.offChoicePending) this.syncHelp();
        this.begun = this.begin().catch((error) => log.error('[consent] the consent flow failed to start:', error));
        if (this.deps.every) {
            this.stopTimers.push(this.deps.every(() => void this.pollOnce(), this.deps.pollMs ?? 10_000));
        }
    }

    /**
     * The platform now shows the chat as turned off for the VP (found by its
     * periodic chat check, not by a failed post): nothing more is posted, and
     * the detail line says so.
     */
    async noteChatTurnedOff(): Promise<void> {
        if (this.chatOff || !this.active || !this.io) return;
        this.chatOff = true;
        this.noticeRetry = null;
        this.noticeRecordWanted = false;
        log.always('[consent] the meeting chat is turned off for the Virtual Participant; nothing more is posted there');
        // An opt-in meeting whose notice was never posted now cannot be granted:
        // the detail says why, rather than what else it waits for.
        await this.writeNoticeDetail();
    }

    /**
     * The platform handler can no longer read the participant list for the
     * rest of the meeting (its readRoster answers null from now on, and the
     * roster falls back to the attendee count and the names seen). While each
     * participant's consent is awaited the detail line says so, and names the
     * owner-attests rule as the way to start recording.
     */
    async noteParticipantListLost(): Promise<void> {
        if (this.participantListLost || !this.active || !this.io) return;
        this.participantListLost = true;
        await this.writeDetail(this.baseDetail ?? null);
    }

    /** The meeting is over. */
    stop(): void {
        this.stopped = true;
        this.syncListening();
        setConsentHelpActive(false);
        for (const stopTimer of this.stopTimers) stopTimer();
        this.stopTimers = [];
        if (this.noticeRepostTimer) clearTimeout(this.noticeRepostTimer);
        if (this.rosterSyncTimer) clearTimeout(this.rosterSyncTimer);
    }

    private async begin(): Promise<void> {
        this.attachedAt = this.clock();
        if (this.held) {
            // In the meeting, though not capturing: JOINED rather than JOINING
            // on the platforms whose handler does not say so itself.
            try {
                await this.deps.markJoined?.();
            } catch (error) {
                log.warn(`[consent] could not report JOINED: ${String(error)}`);
            }
            await this.writeDetail('Waiting for consent…');
        }
        // In the meeting now, so a reply said aloud can be heard.
        this.syncListening();
        // The notice is posted at once, before the meeting record and its
        // consent are started (several API calls, which take seconds): some
        // the Teams browser join has seen the chat turned off for the VP shortly
        // after it was admitted. It is recorded as posted once consent has started
        // (afterStart). A mode that is not known yet posts nothing.
        if ((this.plan.mode === 'notify' || this.plan.mode === 'opt_in') && !this.offChoicePending && !this.choiceUnread) {
            this.earlyNoticeMode = this.plan.mode;
            this.earlyNoticeRule = this.plan.rule;
            await this.loadRetentionText();
            await this.postNotice(this.localNotice(), false);
        }
        if (this.held) {
            // The meeting record has to exist before its consent can start, and
            // a withheld meeting has not started transcription, which is what
            // would otherwise create it.
            try {
                await this.deps.createMeeting();
            } catch (error) {
                log.warn(`[consent] could not send the meeting's START event: ${String(error)}`);
            }
        }
        const ok = await this.ensureStarted();
        if (!ok && this.plan.mode !== 'unknown' && !this.noticePosted && !this.noticeRetry) {
            // Participants are told even when the record cannot be written yet;
            // it is recorded once the API answers (pollOnce retries).
            await this.postNotice(this.localNotice(), false);
        }
    }

    /** Starts the meeting's consent, once; true when it has started. */
    private async ensureStarted(): Promise<boolean> {
        if (this.started) return true;
        if (!this.starting) {
            this.starting = this.startConsent().finally(() => {
                this.starting = null;
            });
        }
        return this.starting;
    }

    private async startConsent(): Promise<boolean> {
        this.api = this.api ?? this.deps.api();
        if (!this.api) return false;
        const attempts = this.deps.startAttempts ?? 24;
        let requested: Record<string, string> = { ...this.plan.requested };
        for (let attempt = 1; attempt <= attempts && !this.stopped; attempt += 1) {
            if (this.choiceUnread) {
                if (!(await this.rereadChoice())) {
                    await this.sleep(this.deps.startRetryMs ?? 5000);
                    continue;
                }
                this.offChoicePending =
                    this.plan.mode === 'off' &&
                    this.plan.requested.Mode === 'off' &&
                    !!this.settingsRead &&
                    this.settingsRead.mode !== 'off';
                if (this.plan.mode === 'off' && !this.offChoicePending) {
                    await this.finishWithoutConsent();
                    return true;
                }
                requested = { ...this.plan.requested };
            }
            try {
                const record = await this.api.start({
                    ...requested,
                    LmaUser: this.deps.lmaUser,
                    MeetingName: this.deps.meetingName,
                    // Sent only when true, so the input is unchanged for a VP recording no video.
                    ...(this.recordsVideo() ? { IncludesVideo: true } : {}),
                });
                // Before any read of the record can be applied (a poll may run
                // while afterStart reads it back), so an objection that was on
                // the record when this VP started is never taken for a new one.
                this.acknowledgeObjectionsOnRecord(record);
                this.started = true;
                await this.afterStart(record);
                return true;
            } catch (error) {
                if (error instanceof ConsentApiError && error.choiceRefused && Object.keys(requested).length > 0) {
                    // The meeting's own choice was refused (the deployment does
                    // not allow it, or consent is already under way in another
                    // mode); the deployment's or the meeting's own applies.
                    log.warn(`[consent] startMeetingConsent refused this meeting's choice (${error.message}); starting with the deployment's`);
                    requested = {};
                    continue;
                }
                log.info(`[consent] consent could not be started yet (attempt ${attempt}): ${String(error)}`);
                if (this.plan.mode === 'notify' && !this.noticePosted && !this.stopped) {
                    // Capture is already on in a notify meeting, so participants
                    // are told now; the posting is recorded once consent starts.
                    // One that could not be posted is tried again when it is due.
                    if (this.noticeRetry) await this.retryNoticeIfDue();
                    else await this.postNotice(this.localNotice(), false);
                }
                await this.sleep(this.deps.startRetryMs ?? 5000);
            }
        }
        return false;
    }

    /** One more read of the meeting's own choice; true once it has been read. */
    private async rereadChoice(): Promise<boolean> {
        if (!this.readChoice) return false;
        try {
            const choice = await this.readChoice();
            this.choiceUnread = false;
            this.plan = planConsent(choice, this.settingsRead);
            log.always(`[consent] this meeting's consent choice was read: mode=${this.plan.mode}${this.plan.rule ? ` rule=${this.plan.rule}` : ''}`);
            return true;
        } catch (error) {
            log.warn(`[consent] this meeting's consent choice still cannot be read; capture stays withheld: ${String(error)}`);
            return false;
        }
    }

    private async afterStart(started: ConsentRecord | null): Promise<void> {
        if (this.offChoicePending) {
            this.offChoicePending = false;
            if (started?.Mode === 'off') {
                log.always("[consent] this meeting's choice of mode off is on its record; nothing else to do");
                // Releases capture if it was withheld while the choice was unread.
                await this.finishWithoutConsent();
                return;
            }
            // Refused, or the record was already in another mode: run that.
            this.syncHelp();
        }
        let record = started;
        try {
            const state = await this.api!.get();
            record = state.record ?? record;
            const phrases = state.settings;
            if (phrases?.ConsentPhrases?.length) this.settings = { ...this.settings, consentPhrases: phrases.ConsentPhrases };
            if (phrases?.ObjectionPhrases?.length) this.settings = { ...this.settings, objectionPhrases: phrases.ObjectionPhrases };
            if (typeof phrases?.KeepEvidenceScreenshots === 'boolean') this.keepEvidenceScreenshots = phrases.KeepEvidenceScreenshots;
            if (consentHelpActive()) this.syncHelp();
        } catch (error) {
            log.warn(`[consent] could not read the consent settings back; using the configuration's phrases: ${String(error)}`);
        }
        // The objections in the start answer were acknowledged when it came
        // back; one that reached the record after it is new and acted on. Only
        // a start that answered no record leaves this read to say which were
        // there before.
        if (!started) this.acknowledgeObjectionsOnRecord(record);
        // Replies read before consent started go on the record first, so the
        // record the gate is applied from already holds them.
        await this.flushPendingEvents();
        await this.applyRecord(record);
        if (record?.Mode === 'off') {
            log.always('[consent] the meeting runs in mode off; nothing to do');
            await this.finishWithoutConsent();
            return;
        }
        if (!this.noticePosted) {
            // Also when an earlier attempt could not be posted: this one is
            // recorded if it is posted, and tried again if it is not.
            await this.postNotice(record?.NoticeText || this.localNotice(), true);
        } else if (
            this.earlyNoticeMode &&
            record?.Mode &&
            (record.Mode !== this.earlyNoticeMode ||
                (record.Mode === 'opt_in' && (record.Rule ?? null) !== this.earlyNoticeRule) ||
                (!!record.NoticeText && !(this.postedNoticeText ?? '').includes(noticeChatMessages(record.NoticeText).join(' '))))
        ) {
            // The notice posted at once is not the record's: the meeting's own
            // choice was refused, so it runs in another mode or rule, or its
            // consent was started earlier with a notice of its own. The
            // record's notice is posted, and recorded, instead.
            log.always(
                `[consent] the meeting's record (mode ${record.Mode}${record.Rule ? ` rule=${record.Rule}` : ''}) has another notice ` +
                    `than the one posted at once (mode ${this.earlyNoticeMode}${this.earlyNoticeRule ? ` rule=${this.earlyNoticeRule}` : ''}); posting the record's notice`,
            );
            this.noticePosted = false;
            await this.postNotice(record.NoticeText || this.localNotice(), true);
        } else {
            // Posted before the record could be written: record now exactly
            // what was posted, as the record is evidence of it.
            const posted = this.postedNoticeText || record?.NoticeText || this.localNotice();
            await this.recordPostedNotice(posted);
        }
        await this.syncRoster();
    }

    /**
     * Objections already on the record when this VP started its consent (a VP
     * that restarted, or one launched after an objection) were acknowledged
     * before, by the VP that was there or by whoever launched this one after
     * it; only new ones are acted on, so they do not make this VP leave.
     */
    private acknowledgeObjectionsOnRecord(record: ConsentRecord | null): void {
        for (const event of record?.Events ?? []) {
            if (event.Decision === 'objection' && event.EventId) this.handledObjections.add(event.EventId);
        }
    }

    /** The meeting turned out to run in mode off: capture as the VP always has. */
    private async finishWithoutConsent(): Promise<void> {
        const wasHeld = this.held;
        this.plan = { mode: 'off', rule: null, requested: {} };
        this.held = false;
        this.syncLiveView(true);
        this.syncListening();
        if (wasHeld && !this.userPaused) {
            this.deps.capture.release();
            await this.say(this.deps.startMessages());
        }
        if (wasHeld) await this.writeDetail(null);
        await this.startDeferredVideo();
        this.stop();
    }

    private recordsVideo(): boolean {
        return this.deps.videoRecorded?.() === true;
    }

    private localTemplate(): string {
        return this.plan.mode === 'opt_in' ? this.settings.optInNoticeText : this.settings.notifyNoticeText;
    }

    /**
     * Reads the retention sentences once, for a notice that names {retention}, so
     * the notice posted before consent has started is the one the API renders. A
     * read that fails, or takes longer than RETENTION_READ_MS, leaves them empty:
     * the notice is then posted without them, and the record's notice, which the
     * API renders with them, is posted after it (afterStart).
     */
    private async loadRetentionText(): Promise<void> {
        if (this.retentionText || !this.localTemplate().includes(RETENTION_PLACEHOLDER)) return;
        this.api = this.api ?? this.deps.api();
        if (!this.api?.retentionText) return;
        let timer: ReturnType<typeof setTimeout> | undefined;
        const timeout = new Promise<string>((resolve) => {
            timer = setTimeout(() => resolve(''), RETENTION_READ_MS);
        });
        try {
            this.retentionText = await Promise.race([this.api.retentionText(), timeout]);
        } catch (error) {
            log.warn(`[consent] could not read the retention sentences: ${String(error)}`);
        } finally {
            if (timer) clearTimeout(timer);
        }
    }

    /**
     * The notice rendered here, for when the API cannot be reached: as the API
     * renders it, with the video sentence after it when this VP records video.
     */
    private localNotice(): string {
        const notice = renderNotice(this.localTemplate(), {
            lmaUser: this.deps.lmaUser,
            meeting: this.deps.meetingName,
            consentPhrase: this.settings.consentPhrases[0],
            objectionPhrase: this.settings.objectionPhrases[0],
            retention: this.retentionText,
        });
        return this.recordsVideo() && this.settings.videoNoticeText
            ? `${notice} ${this.settings.videoNoticeText}`
            : notice;
    }

    /**
     * Posts the notice (with a line for the owner-attests rule and the reply
     * line) and, when `record`, records it. The notice is recorded as posted
     * only when the platform says every message of it was posted: in Notify
     * the record is granted once it is, so a notice nobody could see must not
     * be. One that was not posted is tried again by retryNoticeIfDue.
     */
    private async postNotice(notice: string, record: boolean, leadIn: string = ''): Promise<void> {
        if (this.stopped || this.chatOff) return;
        if (this.noticeInFlight) {
            if (record) this.noticeRecordWanted = true;
            return;
        }
        this.noticeInFlight = true;
        try {
            await this.postNoticeNow(notice, record, leadIn);
        } finally {
            this.noticeInFlight = false;
        }
    }

    private async postNoticeNow(notice: string, record: boolean, leadIn: string = ''): Promise<void> {
        // A lead-in (why the notice is posted again) starts the notice's first
        // message, and is split with it, so it does not add a message of its own.
        const messages = noticeChatMessages(leadIn ? `${leadIn} ${notice}` : notice);
        if (this.plan.mode === 'opt_in' && this.plan.rule === 'owner_attests') {
            messages.push(`Recording starts when ${this.deps.lmaUser} confirms in LMA that everyone has agreed.`);
        }
        // The notice texts are shared with every capture method, which read
        // replies in different places; this VP reads the chat, and listens
        // where the deployment says to.
        messages.push(this.replyLine());
        // The notice is always posted; it also names the attendees whose
        // consent is on record, given in advance, so the others know who is
        // still asked and anyone can object.
        const covered = coveredInAdvance(this.record);
        if (covered.length > 0) {
            messages.push(advanceConsentLine(covered, this.firstPhrases()[1]));
            for (const name of covered) this.announcedAdvance.add(normalizeParticipantName(name));
        }
        if (this.held && this.noticePosted && this.eachParticipant) {
            messages.push('Recording and transcription are paused until everyone present has consented.');
        }
        const posted = await this.say(messages);
        if (!posted && this.io?.chatTurnedOff?.()) {
            log.always('[consent] the notice was not posted, and is not tried again');
            await this.noteChatTurnedOff();
            return;
        }
        if (!posted) {
            const attempts = (this.noticeRetry?.attempts ?? 0) + 1;
            // A notice that should be recorded stays so on a later attempt.
            const toRecord = record || this.noticeRecordWanted || this.noticeRetry?.record === true;
            this.noticeRecordWanted = false;
            if (attempts >= MAX_NOTICE_ATTEMPTS) {
                this.noticeRetry = null;
                this.noticeGivenUp = true;
                log.warn(
                    `[consent] the notice could not be posted in the chat after ${attempts} attempts; ` +
                        'it is not recorded as posted, and is not tried again until somebody joins',
                );
                await this.writeNoticeDetail();
                return;
            }
            // A new round of attempts (somebody joined after the last one ran out).
            this.noticeGivenUp = false;
            this.noticeRetry = { notice, record: toRecord, leadIn, attempts, lastAttemptAt: this.clock() };
            log.warn(
                `[consent] the notice could not be posted in the chat (attempt ${attempts}); ` +
                    `it is not recorded as posted, and is tried again in ${Math.round(this.noticeRetryMs / 1000)} s`,
            );
            return;
        }
        this.noticeRetry = null;
        this.noticeGivenUp = false;
        this.noticePosted = true;
        this.postedNoticeText = messages.join(' ');
        this.lastNoticeAt = this.clock();
        log.info(`[consent] notice posted in the chat (${messages.length} message${messages.length === 1 ? '' : 's'})`);
        const recordIt = record || this.noticeRecordWanted;
        this.noticeRecordWanted = false;
        if (recordIt) await this.recordPostedNotice(messages.join(' '));
    }

    /**
     * Rewrites the detail line from the record when the notice's state has
     * changed (the chat turned off, or its attempts used up) and an opt-in
     * meeting is waiting for its notice; otherwise the line as last asked for.
     * Not while an objection is being recorded or the VP is leaving, whose own
     * line (setGate) stays.
     */
    private async writeNoticeDetail(): Promise<void> {
        const record = this.record;
        const waitingForNotice =
            this.held && !!record && record.Mode === 'opt_in' && !record.NoticePostedAt && !this.objectionAwaitingRecord && !this.leaving;
        await this.writeDetail(waitingForNotice && record ? this.detailFor(record) : (this.baseDetail ?? null));
    }

    /** Records a notice posted in the chat on the meeting. */
    private async recordPostedNotice(text: string): Promise<void> {
        this.noticeRecording = true;
        try {
            await this.callApi((api) => api.recordNotice(text));
        } finally {
            this.noticeRecording = false;
        }
    }

    /**
     * An opt-in meeting is granted only once its notice is recorded as posted,
     * so a notice that is in the chat but did not reach the record (its write
     * failed) is recorded again on the next poll.
     */
    private async recordNoticeIfMissing(): Promise<void> {
        if (this.plan.mode !== 'opt_in' || !this.noticePosted || !this.postedNoticeText) return;
        // Not while consent is starting: afterStart records the notice itself.
        if (!this.record || this.record.NoticePostedAt || this.noticeRecording || this.noticeInFlight || this.starting || this.stopped) return;
        // At most once per NOTICE_RETRY_MS, so a write that keeps failing is
        // not repeated on every poll; logged on the first try only.
        const now = this.clock();
        if (this.noticeRecordRetries > 0 && now - this.noticeRecordRetryAt < this.noticeRetryMs) return;
        if (this.noticeRecordRetries === 0) log.info('[consent] the posted notice is not on the record yet; recording it again');
        this.noticeRecordRetries += 1;
        this.noticeRecordRetryAt = now;
        await this.recordPostedNotice(this.postedNoticeText);
    }

    private get noticeRetryMs(): number {
        return this.deps.noticeRetryMs ?? NOTICE_RETRY_MS;
    }

    /** Tries again to post a notice that could not be posted, once its wait is over. */
    private async retryNoticeIfDue(): Promise<void> {
        const pending = this.noticeRetry;
        if (!pending || this.stopped || this.noticeInFlight) return;
        if (this.clock() - pending.lastAttemptAt < this.noticeRetryMs) return;
        log.info(`[consent] posting the notice again (attempt ${pending.attempts + 1})`);
        // Recorded only once consent has started: callApi does nothing before,
        // and afterStart records a notice posted before it.
        await this.postNotice(pending.notice, pending.record, pending.leadIn);
    }

    /** The deployment's first consent and objection phrases, as the reply instructions give them. */
    private firstPhrases(): [string, string] {
        return [this.settings.consentPhrases[0] || 'I consent', this.settings.objectionPhrases[0] || 'I object'];
    }

    /** `LMA help`'s consent line, in the same form as the reply line. */
    private syncHelp(): void {
        const [consent, objection] = this.firstPhrases();
        setConsentHelpActive(true, this.readsSpokenReplies, { consent, objection }, !!this.io?.sendersHidden);
    }

    /** The line that follows every notice: how to reply, in the forms this VP reads. */
    replyLine(): string {
        const [consent, objection] = this.firstPhrases();
        if (!this.readsSpokenReplies) return CHAT_ONLY_REPLY_LINE(consent, objection, this.deps.lmaUser);
        if (this.io?.sendersHidden) return SPOKEN_REPLY_LINE(consent, objection);
        return REPLY_LINE(consent, objection);
    }

    /** Posts in the chat; true when every message was posted. */
    private async say(messages: string[]): Promise<boolean> {
        const wanted = messages.filter((message) => message && message.trim());
        if (!this.io || this.chatOff) return false;
        if (wanted.length === 0) return true;
        for (const message of wanted) this.posted.add(normalizeReplyText(message));
        try {
            return (await this.io.sendMessages(wanted)) === true;
        } catch (error) {
            log.warn(`[consent] could not post in the chat: ${String(error)}`);
            return false;
        }
    }

    /** Whether `text` is something this flow posted (for handlers that see their own messages). */
    isOwnMessage(text: string): boolean {
        const normalized = normalizeReplyText(text || '');
        return (
            this.posted.has(normalized) ||
            (['chat', 'chat_and_voice', 'voice'] as const).some(
                (route) =>
                    normalized === normalizeReplyText(consentHelpLineFor(route)) ||
                    normalized ===
                        normalizeReplyText(
                            consentHelpLineFor(route, { consent: this.firstPhrases()[0], objection: this.firstPhrases()[1] }),
                        ),
            )
        );
    }

    /** Runs one API call after the ones before it, and applies the record it answers with. */
    private callApi(call: (api: ConsentApi) => Promise<ConsentRecord | null>, onRecord?: (record: ConsentRecord) => void): Promise<ConsentRecord | null> {
        const run = async (): Promise<ConsentRecord | null> => {
            if (!this.api || !this.started) return null;
            try {
                const record = await call(this.api);
                if (record) {
                    onRecord?.(record);
                    await this.applyRecord(record);
                }
                return record;
            } catch (error) {
                log.warn(`[consent] a consent API call failed: ${String(error)}`);
                return null;
            }
        };
        const next = this.apiChain.then(run, run);
        this.apiChain = next;
        return next;
    }

    /** Acts on what the record now says. */
    private async applyRecord(record: ConsentRecord | null): Promise<void> {
        if (!record) return;
        const previous = this.record;
        if (previous?.Version != null && record.Version != null && record.Version < previous.Version) return;
        this.record = record;
        if (isConsentMode(record.Mode) && record.Mode !== this.plan.mode) {
            log.always(`[consent] the meeting's consent runs in mode ${record.Mode}${record.Rule ? ` (${record.Rule})` : ''}`);
        }
        if (isConsentMode(record.Mode)) {
            this.plan = { ...this.plan, mode: record.Mode, rule: isConsentRule(record.Rule) ? record.Rule : null };
        }
        if (record.Mode === 'off') return;

        const fresh = (record.Events ?? []).filter(
            (event) => event.Decision === 'objection' && event.EventId && !this.handledObjections.has(event.EventId),
        );
        for (const event of fresh) {
            this.handledObjections.add(event.EventId as string);
            // The participant's latest reply is now this objection, so a
            // consent they reply in the chat afterwards is new, not a repeat.
            this.localDecisions.set(normalizeParticipantName(event.ParticipantName), 'objection');
        }
        // A VP that has already decided to leave (after an objection in the
        // chat, aloud, or on the record) posts nothing more and leaves once.
        const alreadyLeaving = this.leaving;
        // Decided before the gate is applied, as in onObjection, so a VP about
        // to leave never starts listening for replies it would not stay for.
        const leaveNow = fresh.length > 0 && this.settings.leaveOnObjection && !this.leaving && !!this.io;
        if (leaveNow) this.leaving = true;

        await this.announceAdvanceConsents();
        await this.setGate(record.CaptureAllowed === true, record);

        if (alreadyLeaving && fresh.length > 0) {
            log.always(`[consent] ${fresh.length} more objection(s) on the record; the Virtual Participant is already leaving`);
            return;
        }
        let evidence: Promise<unknown> = Promise.resolve();
        for (const [index, event] of fresh.entries()) {
            // Recorded somewhere else: by a signed-in user, in the meeting
            // page's Consent section or through the API, or a consent given in
            // advance that was withdrawn.
            const name = event.ParticipantName || 'A participant';
            log.always(`[consent] objection recorded for ${JSON.stringify(name)} (source ${event.Source})`);
            const leaving = leaveNow && index === fresh.length - 1 ? ' It will now leave the meeting.' : '';
            await this.say([
                (event.Source === 'pre_meeting'
                    ? `${name} withdrew the consent they gave in advance. Live Meeting Assistant has stopped recording and transcribing.`
                    : `An objection for ${name} was recorded in LMA. Live Meeting Assistant has stopped recording and transcribing.`) +
                    leaving,
            ]);
            evidence = this.queueEvidence(`after an objection for ${name} was recorded in LMA`, false, {
                eventId: event.EventId ?? undefined,
            });
        }
        if (leaveNow) {
            // Not awaited: this runs inside an API call (callApi), and the
            // screenshots it waits for are stored by API calls queued behind it.
            // Empty when the record names nobody: the exit detail then says "a participant".
            const objector = fresh[fresh.length - 1].ParticipantName || '';
            void this.leaveAfterObjection(objector, evidence).catch((error) =>
                log.error('[consent] could not leave the meeting after an objection:', error),
            );
        }
        if (record.Status === 'granted' && previous?.Status !== 'granted' && this.noticePosted) {
            const { note, event } = grantEvidenceSubject(record, this.plan.mode);
            if (event && event.Source === 'chat' && this.repliesImaged.has(normalizeParticipantName(event.ParticipantName))) {
                // That reply, and each typed reply before it, has its own chat
                // screenshot: the grant adds who was present.
                this.queueEvidence(`when consent was granted`, false, { only: 'participants' });
            } else {
                const check = checkedForEvent(event);
                this.queueEvidence(note, check, {
                    eventId: event?.EventId ?? undefined,
                    replyText: check && event?.Text ? event.Text : undefined,
                });
            }
        }
    }

    /**
     * Posts, and records as a notice, the line naming the attendees newly
     * covered by a consent given in advance, once the notice is in the chat. A
     * notice posted later names every attendee covered then.
     */
    private async announceAdvanceConsents(): Promise<void> {
        if (!this.noticePosted || this.noticeInFlight || this.stopped || this.chatOff) return;
        // Recorded as a notice, so in opt-in not before the notice itself is on
        // the record: the first notice recorded is the one that grants the meeting.
        if (this.plan.mode === 'opt_in' && !this.record?.NoticePostedAt) return;
        const fresh = coveredInAdvance(this.record).filter(
            (name) => !this.announcedAdvance.has(normalizeParticipantName(name)),
        );
        if (fresh.length === 0) return;
        const line = advanceConsentLine(fresh, this.firstPhrases()[1]);
        log.always(`[consent] ${fresh.length} attendee(s) covered by consent given in advance`);
        // Named once the line is in the chat; a line that could not be posted
        // is tried again with the next record, or carried by the next notice.
        if (await this.say([line])) {
            for (const name of fresh) this.announcedAdvance.add(normalizeParticipantName(name));
            void this.callApi((api) => api.recordNotice(line));
        }
    }

    /**
     * Holds or allows the live view to match capture. Each change is sent once,
     * after the one before it, and a failure is logged: the token resolvers
     * apply the same rule when a viewer asks to connect.
     */
    private syncLiveView(allowed: boolean): void {
        const control = this.deps.liveView;
        if (!control || this.liveViewHeld === !allowed) return;
        // Set at once, so the same change is not sent twice while it runs; put
        // back when the VNC server did not take it, so the next gate
        // evaluation (setGate, from the record poll) sends it again.
        this.liveViewHeld = !allowed;
        this.liveViewSync = this.liveViewSync
            .then(() => (allowed ? control.allow() : control.hold()))
            .catch((error) => {
                if (this.liveViewHeld === !allowed) this.liveViewHeld = allowed;
                log.warn(`[consent] could not ${allowed ? 'allow' : 'hold'} the live view: ${String(error)}`);
            });
    }

    /** Settles once the last live-view change has been sent (tests). */
    liveViewSettled(): Promise<void> {
        return this.liveViewSync;
    }

    /** Withholds or allows capture as the record says. */
    private async setGate(recordAllows: boolean, record: ConsentRecord): Promise<void> {
        // A VP leaving after an objection does not start capture again, even
        // where a later reply on the record would allow it. An opt-in meeting
        // is captured only once its notice is on the record as posted, as the
        // resolver grants it (lma_consent.evaluate), whatever CaptureAllowed says.
        const noticeOnRecord = record.Mode !== 'opt_in' || !!record.NoticePostedAt;
        const allowed = recordAllows && noticeOnRecord && !this.objectionAwaitingRecord && !this.leaving;
        this.syncLiveView(allowed);
        if (!allowed) {
            if (!this.held) {
                this.held = true;
                if (this.deps.capture.isOn()) this.deps.capture.hold();
                log.always(`[consent] capture withheld: ${latestReason(record)}`);
            }
            this.syncListening();
            await this.stopVideo();
            await this.writeDetail(
                this.objectionAwaitingRecord || this.leaving
                    ? 'Not recording: a participant objected to recording.'
                    : this.detailFor(record),
            );
            return;
        }
        if (this.held) {
            this.held = false;
            // Closed before capture starts, so nothing heard while consent was
            // awaited reaches the transcript.
            this.syncListening();
            log.always(`[consent] capture allowed: ${latestReason(record)}`);
            const lines = [this.grantLine(record)];
            if (this.userPaused) {
                lines.push(`Transcription stays paused, as asked; type "LMA ${details.startCommand.toLowerCase()}" to resume it.`);
                await this.say(lines);
            } else {
                await this.say(lines);
                this.deps.capture.release();
                await this.say(this.deps.startMessages());
            }
            await this.writeDetail(null);
        }
        await this.startDeferredVideo();
    }

    private grantLine(record: ConsentRecord): string {
        if (this.plan.mode === 'notify') {
            // Said only after an objection; a meeting that was only waiting for
            // its mode to be known just starts.
            return this.handledObjections.size > 0 ? 'Nobody present objects to recording now.' : '';
        }
        if (this.plan.rule === 'owner_attests') return `${this.deps.lmaUser} confirmed in LMA that everyone has agreed.`;
        return record.Status === 'granted' ? 'Everyone present has consented.' : 'Consent was given.';
    }

    private detailFor(record: ConsentRecord): string {
        if (record.Status === 'objected') return 'Not recording: a participant objected to recording.';
        if (record.Mode === 'opt_in' && !record.NoticePostedAt) {
            // The notice is what an opt-in meeting waits for first: until it is
            // in the meeting nobody has been asked.
            if (this.chatOff && !this.noticePosted) return NOTICE_CHAT_OFF_DETAIL;
            if (this.noticeGivenUp && !this.noticePosted) return NOTICE_NOT_POSTED_DETAIL;
        }
        if (this.plan.mode === 'opt_in' && this.plan.rule === 'owner_attests') {
            if (record.Attestation && !record.NoticePostedAt) return NOTICE_PENDING_DETAIL;
            return 'Waiting for consent: the meeting owner has not yet confirmed in LMA that everyone agreed.';
        }
        // Only once the handler has had time to report a count: until its
        // first reading every platform looks like one that gives none.
        if (this.roster.seats === null && !this.roster.rosterIsComplete && this.clock() - this.attachedAt >= COUNT_GRACE_MS) {
            return 'Waiting for consent: this meeting platform does not show LMA how many people are present, so each participant\'s consent cannot be confirmed.';
        }
        if (this.io?.sendersHidden && !this.readsSpokenReplies) {
            return 'Waiting for consent: this meeting platform does not show LMA who sent a chat message, so each participant\'s consent cannot be confirmed. Choose the owner-attests rule for meetings on it, or turn on reading spoken replies.';
        }
        const waiting = waitingFor(record);
        if (record.Mode === 'opt_in' && !record.NoticePostedAt && waiting.length === 0 && (record.Participants ?? []).length > 0) {
            return NOTICE_PENDING_DETAIL;
        }
        // Where the chat shows no sender, consent can only be given aloud.
        const aloud = this.io?.sendersHidden
            ? ` On this meeting platform consent is given aloud ("LMA, ${this.firstPhrases()[0]}"), not in the chat.`
            : '';
        if (waiting.length === 0) return `Waiting for consent: no participants are listed yet.${aloud}`;
        return `Waiting for consent: ${waiting.length} of ${(record.Participants ?? []).length} participants present have not consented yet.${aloud}`;
    }

    private async writeDetail(detail: string | null): Promise<void> {
        this.baseDetail = detail;
        // While each participant's consent is awaited, a participant list
        // that can no longer be read is said too.
        const listed = detail && this.participantListLost && this.eachParticipant && this.held ? `${detail} ${PARTICIPANT_LIST_LOST_DETAIL}` : detail;
        // Once the chat is off the detail line says so, whatever else it says.
        // (NOTICE_CHAT_OFF_DETAIL says so itself.)
        const shown =
            this.chatOff && listed !== NOTICE_CHAT_OFF_DETAIL ? (listed ? `${listed} ${CHAT_OFF_DETAIL}` : CHAT_OFF_DETAIL) : listed;
        if (shown === this.lastDetail) return;
        this.lastDetail = shown;
        try {
            await this.deps.setStatusDetail(shown);
        } catch (error) {
            log.warn(`[consent] could not write the status detail: ${String(error)}`);
        }
    }

    /**
     * Starting and stopping the screen recording run on a chain of their own,
     * in the background: stopping finalises the whole recording so far, which
     * in a long meeting takes far longer than a chat round trip, and starting
     * waits for the audio device. Nothing else waits for either; the
     * decision is taken (the state below) at once.
     */
    private onVideoChain(what: string, run: () => Promise<void>): void {
        const step = async (): Promise<void> => {
            try {
                await run();
            } catch (error) {
                log.warn(`[consent] could not ${what} the screen recording: ${String(error)}`);
            }
        };
        this.videoChain = this.videoChain.then(step, step);
    }

    private async startDeferredVideo(): Promise<void> {
        if (this.video !== 'deferred' || !this.deps.capture.isOn()) return;
        this.video = 'live';
        this.onVideoChain('start', () => this.deps.capture.startVideo());
    }

    private async stopVideo(): Promise<void> {
        if (this.video !== 'live') return;
        this.video = 'stopped';
        log.always('[consent] screen recording stopped for the rest of the meeting');
        this.onVideoChain('stop', () => this.deps.capture.stopVideo());
    }

    /** Settles once every start and stop of the screen recording asked for so far has finished. */
    videoSettled(): Promise<void> {
        return this.videoChain;
    }

    /**
     * One chat message, from a platform handler. True when it was a consent
     * reply (or a refused "LMA start"), which the handler should then not treat
     * as anything else. Every handler calls it before all of its own chat
     * commands, the dismissal command included; no dismissal command is a
     * reply (classifyChatReply), so the order only matters for a message such
     * as "LMA, stop recording", which is an objection and not a dismissal.
     *
     * `senderId` is the sender's platform participant id, on the joins whose
     * platform gives the same id with the active speaker (Teams through Azure
     * Communication Services, the Zoom Meeting SDK). A reply is linked to the
     * transcript speaker last written with that id (platformIdentityLinkFor).
     */
    async handleChat(
        sender: string | null,
        text: string | null,
        senderId?: string | number | null,
        message: ChatMessageMeta = {},
    ): Promise<boolean> {
        if (!this.active || this.offChoicePending || !text || !text.trim()) return false;
        const receivedAt = new Date(this.clock()).toISOString();
        if (this.isOwnMessage(text) || this.roster.isOwnIdentity(sender)) return false;
        // A sender shown only as a placeholder ("Unknown") is nobody this flow
        // can name: their reply is read as one with no sender.
        if (sender && this.roster.isOwn(sender)) sender = null;
        // Whether this message is the first sign of a newcomer: a sender never
        // seen in this meeting, not on the consent record's list, and not one of
        // the seats already counted, since every counted seat has a name.
        const firstSighting =
            !!sender && !this.roster.hasEverSeen(sender) && !this.isListed(sender) && !this.roster.hasUnaccountedSeat;
        if (sender && this.roster.noteSeen(sender)) this.scheduleRosterSync();

        if (matchesChatCommand(text, details.startCommand)) {
            if (this.held) {
                log.info('[consent] "LMA start" refused: consent is not given');
                await this.say([this.startRefusal()]);
                return true;
            }
            this.userPaused = false;
            return false;
        }
        if (matchesChatCommand(text, details.pauseCommand)) {
            this.userPaused = true;
            return false;
        }
        const decision = classifyChatReply(text, this.settings.consentPhrases, this.settings.objectionPhrases);
        if (!decision) return false;
        await this.onDecision(sender, decision, text, 'chat', undefined, platformId(senderId ?? undefined), {
            receivedAt,
            meta: message,
            firstSighting,
        });
        return true;
    }

    /**
     * One final utterance heard in the meeting, from the transcription service
     * while the meeting is captured or from the consent listener while consent
     * is awaited, attributed to the participant the VP showed speaking (null
     * when it cannot name one). Read as a chat message is, the whole utterance
     * being the reply (classifySpokenReply). Answers the decision read in it,
     * or null for ordinary speech, which is dropped here: not kept, not logged.
     * At DEBUG only, the text of an utterance that was not read as a reply but
     * is close to one (isSpokenReplyCandidate: "LMA" or a near miss of it, or
     * a reply phrase) is logged, cut to MAX_LOGGED_CANDIDATE_LENGTH
     * characters, so a missed reply can be diagnosed; caption text never is.
     *
     * An objection stops capture before this returns, so the caller can rely
     * on nothing after it being captured.
     */
    handleSpeech(
        speaker: string | null,
        text: string | null,
        line?: UtteranceLine,
        signal: ReplySignal = 'listening',
        captureShot?: () => Promise<CaptionShot | null>,
    ): ConsentDecision | null {
        if (!this.active || this.offChoicePending || !this.readsSpokenReplies || !text || !text.trim()) return null;
        if (signal === 'captions' && !this.readsCaptionReplies) return null;
        // The VP's own voice (its voice assistant) is never a reply.
        if (this.roster.isOwnIdentity(speaker)) return null;
        if (speaker && this.roster.isOwn(speaker)) speaker = null;
        // A named speaker is somebody present, as one shown speaking is.
        if (speaker && this.roster.noteSeen(speaker)) this.scheduleRosterSync();
        const decision = classifySpokenReply(text, this.settings.consentPhrases, this.settings.objectionPhrases);
        if (!decision) {
            // Caption text is never logged (consent-captions.ts reads its own lines).
            const { consentPhrases, objectionPhrases } = this.settings;
            if (signal !== 'captions' && log.isLevelEnabled('debug') && isSpokenReplyCandidate(text, consentPhrases, objectionPhrases)) {
                const said = JSON.stringify(text.trim().slice(0, MAX_LOGGED_CANDIDATE_LENGTH));
                log.debug(`[consent] a spoken utterance close to a reply was not read as one: ${said}`);
            }
            return null;
        }
        // The same reply, already acted on when the other signal heard it.
        const heard = this.heardBefore(speaker, decision, signal);
        if (heard) {
            this.confirmHeard(heard, signal, captureShot, speaker);
            return decision;
        }
        // The same reply under another name: the participant the captions name.
        const other = this.heardAsSomebodyElse(speaker, decision, signal, text);
        if (other) {
            this.confirmHeard(other, signal, captureShot, speaker, true);
            return decision;
        }
        this.onDecision(speaker, decision, text, 'voice', line, undefined, undefined, { signal, captureShot }).catch((error) =>
            log.error('[consent] a spoken reply could not be handled:', error),
        );
        return decision;
    }

    /**
     * One caption line read as a spoken reply (consent-captions.ts): `text` is
     * the part of the line that matched, `speaker` the name the captions show.
     * `captureShot` takes the image of the line, and is called only when the
     * reply is acted on or confirms one. Answers the decision read, as
     * handleSpeech does.
     */
    handleCaptionReply(speaker: string, text: string, captureShot?: () => Promise<CaptionShot | null>): ConsentDecision | null {
        if (!this.wantsCaptionReplies) return null;
        return this.handleSpeech(speaker, text, undefined, 'captions', captureShot);
    }

    /**
     * A reply acted on within SIGNAL_MATCH_MS that this one, heard by
     * `signal`, is the same as: the same decision from the same participant,
     * heard so far by the other signal only. An objection with no name and a
     * named one are the same objection, as for the chat (isEchoedObjection).
     */
    private heardBefore(speaker: string | null, decision: ConsentDecision, signal: ReplySignal): HeardReply | null {
        const now = this.clock();
        this.heardReplies = this.heardReplies.filter((heard) => now - heard.at < SIGNAL_MATCH_MS);
        const named = speaker && speaker.trim() ? speaker.trim() : null;
        if (!named && decision === 'consent') return null;
        const key = normalizeParticipantName(named ?? UNKNOWN_SENDER);
        const unknown = normalizeParticipantName(UNKNOWN_SENDER);
        return (
            this.heardReplies.find(
                (heard) =>
                    heard.decision === decision &&
                    !heard.signals.has(signal) &&
                    (heard.key === key || (decision === 'objection' && (heard.key === unknown || key === unknown))),
            ) ?? null
        );
    }

    /**
     * A reply acted on within SPEAKER_DISAGREEMENT_MS, heard so far by the
     * other signal only, with the same decision and words as this one but
     * under another named participant: the two signals attribute one reply
     * differently.
     */
    private heardAsSomebodyElse(
        speaker: string | null,
        decision: ConsentDecision,
        signal: ReplySignal,
        text: string,
    ): HeardReply | null {
        const named = speaker && speaker.trim() ? speaker.trim() : null;
        if (!named) return null;
        const key = normalizeParticipantName(named);
        const now = this.clock();
        return (
            this.heardReplies.find(
                (heard) =>
                    heard.decision === decision &&
                    !heard.signals.has(signal) &&
                    heard.key !== key &&
                    now - heard.at < SPEAKER_DISAGREEMENT_MS &&
                    sameWords(heard.event.Text, text),
            ) ?? null
        );
    }

    /**
     * The participant a reply is recorded for is the one the captions name,
     * when the listening session named somebody else: the event moves to them,
     * and the local decision with it. Nothing waits on this; an objection has
     * already stopped capture, and is still in force for whoever made it.
     */
    private reattribute(heard: HeardReply, name: string): void {
        const before = heard.event.ParticipantName;
        const key = normalizeParticipantName(name);
        if (heard.decision === 'consent' && !heard.eventId && this.localDecisions.get(key) === 'consent') heard.alreadyGiven = true;
        if (this.localDecisions.get(heard.key) === heard.decision) this.localDecisions.delete(heard.key);
        heard.key = key;
        heard.event.ParticipantName = name.slice(0, 100);
        delete heard.event.SpeakerLink;
        this.localDecisions.set(key, heard.decision);
        const what = heard.decision === 'objection' ? 'objection' : 'consent';
        log.always(`[consent] the ${what} heard as ${JSON.stringify(before)} is ${JSON.stringify(name)}'s, as the captions name them`);
        // Said only where the chat has already named the first speaker.
        if (heard.decision === 'objection' || heard.eventId) {
            void this.say([`Correction: that ${what} was ${name}'s, as the meeting's captions show, not ${before}'s.`]);
        }
    }

    /** The other signal heard a reply already acted on: noted on its event, with the caption line's image. */
    private confirmHeard(
        heard: HeardReply,
        signal: ReplySignal,
        captureShot?: () => Promise<CaptionShot | null>,
        speaker?: string | null,
        differed = false,
    ): void {
        heard.signals.add(signal);
        heard.event.Signals = orderedSignals(heard.signals);
        if (signal === 'captions' && captureShot && !heard.shot) heard.shot = captureShot();
        if (signal === 'captions' && speaker) heard.captionSpeaker = speaker;
        if (differed) {
            heard.listeningDiffered = true;
            if (signal === 'captions' && speaker) this.reattribute(heard, speaker);
        }
        log.info(
            `[consent] the ${heard.decision} from ${JSON.stringify(heard.event.ParticipantName)} was heard by ${heard.event.Signals.join(' and ')}`,
        );
        void this.syncHeard(heard);
    }

    /**
     * Brings the record up to date with what heard a reply, once its event is
     * on the record: stores the caption line's image against the event, and
     * adds the signals the event does not list yet.
     */
    private async syncHeard(heard: HeardReply): Promise<void> {
        if (!heard.eventId) return;
        if (heard.shot && !heard.shotQueued) {
            heard.shotQueued = true;
            this.queueCaptionEvidence(heard);
        }
        const renamed = heard.recordedName !== undefined && heard.recordedName !== heard.event.ParticipantName;
        const differed = !!heard.listeningDiffered && !heard.recordedDiffered;
        if (heard.signals.size <= heard.recordedSignals && !renamed && !differed) return;
        const signals = orderedSignals(heard.signals);
        const before = { signals: heard.recordedSignals, name: heard.recordedName, differed: heard.recordedDiffered };
        heard.recordedSignals = signals.length;
        heard.recordedName = heard.event.ParticipantName;
        if (heard.listeningDiffered) heard.recordedDiffered = true;
        const eventId = heard.eventId;
        const answer = await this.callApi((api) =>
            api.recordEvent({
                ParticipantName: heard.event.ParticipantName,
                Decision: heard.event.Decision,
                Source: 'voice',
                Signals: signals,
                ConfirmsEventId: eventId,
                ...(heard.listeningDiffered ? { ListeningSpeakerDiffered: true } : {}),
            }),
        );
        if (!answer) {
            // Not on the record; the next reading of the reply sends it again.
            log.warn(`[consent] could not add what heard the ${heard.decision} to its event on the record`);
            heard.recordedSignals = before.signals;
            heard.recordedName = before.name;
            heard.recordedDiffered = before.differed;
        }
    }

    /** A spoken reply was recorded: its event's id, and then what heard it since. */
    private noteHeardRecorded(heard: HeardReply | undefined, record: ConsentRecord | null): void {
        if (!heard) return;
        // Under the name it was sent with, which a caption reading may have changed since.
        heard.eventId =
            recordedEventId(record, heard.event) ?? recordedEventId(record, { ...heard.event, ParticipantName: heard.firstName });
        if (!heard.eventId) return;
        // The first signal is on the record; any other is added by syncHeard,
        // which the resolver applies once however often it is sent.
        heard.recordedSignals = 1;
        heard.recordedName = (record?.Events ?? []).find((e) => e.EventId === heard.eventId)?.ParticipantName ?? heard.firstName;
        heard.recordedDiffered = false;
        void this.syncHeard(heard);
    }

    /**
     * A reply read in the chat or heard. Nothing in it awaits before an
     * objection has stopped capture.
     */
    private async onDecision(
        sender: string | null,
        decision: ConsentDecision,
        text: string,
        source: ReplySource,
        line?: UtteranceLine,
        senderId?: string,
        chat?: { receivedAt: string; meta: ChatMessageMeta; firstSighting?: boolean },
        spoken?: { signal: ReplySignal; captureShot?: () => Promise<CaptionShot | null> },
    ): Promise<void> {
        // Some chat observers report one message twice; the second is dropped.
        const duplicateKey = `${source}|${normalizeParticipantName(sender)}|${normalizeReplyText(text)}`;
        const seenAt = this.recentReplies.get(duplicateKey);
        for (const [key, at] of this.recentReplies) {
            if (this.clock() - at >= DUPLICATE_REPLY_MS) this.recentReplies.delete(key);
        }
        this.recentReplies.set(duplicateKey, this.clock());
        if (seenAt !== undefined && this.clock() - seenAt < DUPLICATE_REPLY_MS) return;
        const named = sender && sender.trim() ? sender.trim() : null;
        if (decision === 'consent' && !named) {
            // Consent counts for a person, and this platform did not say who
            // sent it, or the VP could not tell who said it. An objection
            // without a name still stops capture. Said only where a
            // participant's consent is awaited: elsewhere a bare "I agree" is
            // as likely to be conversation.
            log.info(`[consent] a consent reply with no ${source === 'voice' ? 'speaker' : 'sender'} was not recorded`);
            if (source === 'voice' && this.captionsOn()) {
                // The captions may name who said it; only if they do not is it said.
                const heardAt = this.clock();
                await this.sleep(CAPTION_CONSENT_WAIT_MS);
                const named = this.heardReplies.some(
                    (heard) => heard.decision === 'consent' && heard.signals.has('captions') && heard.at >= heardAt - SPEAKER_DISAGREEMENT_MS,
                );
                if (named) return;
            }
            if (this.eachParticipant) await this.say([this.unattributedConsentLine(source)]);
            return;
        }
        if (named && isPlaceholderName(named)) {
            // A display name that reads as one of the list's placeholders is
            // not a participant this flow can tell apart from the seat it
            // stands for; it is neither counted nor recorded as consent.
            if (decision === 'consent') return;
        }
        await this.onReply(
            named ?? UNKNOWN_SENDER,
            decision,
            text,
            source,
            named ? line : undefined,
            named ? senderId : undefined,
            chat,
            spoken,
        );
    }

    private unattributedConsentLine(source: ReplySource): string {
        if (source === 'voice') {
            return 'Live Meeting Assistant heard consent said aloud but could not tell who said it, so it was not recorded.';
        }
        const [phrase] = this.firstPhrases();
        return (
            'Live Meeting Assistant could not tell who sent that reply, so it was not recorded as consent.' +
            (this.io?.sendersHidden && this.readsSpokenReplies ? ` Say "LMA, ${phrase}" aloud instead.` : '')
        );
    }

    /**
     * Whether an objection is one already acted on that arrived by the other
     * route: said aloud and typed in the chat by the same participant, or with
     * either unnamed, while capture is still stopped by the first.
     */
    private isEchoedObjection(key: string, source: ReplySource): boolean {
        const now = this.clock();
        this.recentObjections = this.recentObjections.filter((o) => now - o.at < CROSS_SOURCE_OBJECTION_MS);
        if (!this.held) return false;
        const unknown = normalizeParticipantName(UNKNOWN_SENDER);
        return this.recentObjections.some((o) => o.source !== source && (o.key === key || o.key === unknown || key === unknown));
    }

    /** Asks for spoken replies to be listened for exactly while capture is withheld in the meeting. */
    private syncListening(): void {
        const want =
            this.readsSpokenReplies && this.held && !!this.io && !this.stopped && !this.leaving && this.plan.mode !== 'off';
        if (want === this.listening) return;
        this.listening = want;
        try {
            this.deps.capture.listen?.(want);
        } catch (error) {
            log.warn(`[consent] could not ${want ? 'start' : 'stop'} listening for spoken replies: ${String(error)}`);
        }
    }

    /** Whether the consent record lists `name` among the participants. */
    private isListed(name: string): boolean {
        const key = normalizeParticipantName(name);
        return (this.record?.Participants ?? []).some((listed) => normalizeParticipantName(listed) === key);
    }

    private startRefusal(): string {
        if (this.record?.Status === 'objected') {
            return 'Live Meeting Assistant cannot start: a participant objected to recording.';
        }
        return 'Live Meeting Assistant cannot start until consent is given.';
    }

    private async onReply(
        name: string,
        decision: ConsentDecision,
        text: string,
        source: ReplySource,
        line?: UtteranceLine,
        senderId?: string,
        chat?: { receivedAt: string; meta: ChatMessageMeta; firstSighting?: boolean },
        spoken?: { signal: ReplySignal; captureShot?: () => Promise<CaptionShot | null> },
    ): Promise<void> {
        const key = normalizeParticipantName(name);
        const message: ReplyMessage | undefined =
            source === 'chat' && chat ? { sender: name, text, receivedAt: chat.receivedAt, meta: chat.meta } : undefined;
        const occurredAt = new Date(this.clock()).toISOString();
        const event: RecordEventInput = {
            ParticipantName: name.slice(0, 100),
            Decision: decision,
            Text: text.slice(0, 500),
            OccurredAt: occurredAt,
            Source: source,
        };
        const link =
            source === 'voice' ? speakerLinkFor(line, key) : source === 'chat' ? platformIdentityLinkFor(senderId) : undefined;
        if (source === 'chat') {
            // Whether the platform gave a sender id and whether it linked the
            // reply, never the id itself: what a live check of a join reads.
            log.info(
                `[consent] chat reply: sender id ${senderId ? 'present' : 'absent'}, ${link ? 'linked to a transcript speaker' : 'not linked'}`,
            );
        }
        if (link) event.SpeakerLink = link;
        if (spoken) event.Signals = [spoken.signal];
        // Kept for SIGNAL_MATCH_MS once acted on, for the other signal to
        // confirm; a caption line's image is taken now, while it is on screen.
        const remember = (): HeardReply | undefined => {
            if (!spoken) return undefined;
            const heard: HeardReply = {
                key,
                decision,
                at: this.clock(),
                signals: new Set([spoken.signal]),
                event,
                firstName: event.ParticipantName,
                recordedSignals: 0,
                shot: spoken.signal === 'captions' ? spoken.captureShot?.() : undefined,
            };
            this.heardReplies.push(heard);
            return heard;
        };
        if (decision === 'objection') {
            if (this.isEchoedObjection(key, source)) {
                log.info(`[consent] an objection ${source === 'voice' ? 'heard' : 'in the chat'} repeats one already acted on; not acted on again`);
                return;
            }
            this.recentObjections.push({ key, source, at: this.clock() });
            await this.onObjection(name, key, event, message, remember());
            return;
        }
        // A consent typed in the chat by somebody never seen in this meeting
        // before names a newcomer as the platform shows them: a sign they are
        // here when the count next rises (noteAttendeeCount). A reply from
        // somebody seen or listed earlier is not kept, since they may leave
        // before it rises; nor is a spoken one, since its speaker can still be
        // corrected from the captions. A reply with no sender never gets here
        // marked as a first sighting.
        if (source === 'chat' && chat?.firstSighting) {
            const now = this.clock();
            for (const [other, read] of this.consentReadAt) {
                if (now - read.at > RECENT_CONSENT_REPLY_MS) this.consentReadAt.delete(other);
            }
            this.consentReadAt.set(key, { name, at: now });
        }
        // Once per participant, whichever route it came by.
        if (this.localDecisions.get(key) === 'consent') return;
        this.localDecisions.set(key, 'consent');
        const heard = remember();
        if (heard && spoken?.signal === 'listening' && this.captionsOn()) {
            // The captions may name who said it; until then nobody is credited.
            await this.sleep(CAPTION_CONSENT_WAIT_MS);
        }
        if (heard?.alreadyGiven) {
            // The captions named somebody whose consent is already on its way to the record.
            log.info('[consent] a consent the captions named for a participant who had consented already was not recorded again');
            return;
        }
        const who = event.ParticipantName;
        const whoKey = heard?.key ?? key;
        log.always(`[consent] consent from ${JSON.stringify(who)} (${source}${spoken ? `, ${event.Signals?.join(' and ')}` : ''})`);
        // Up to MAX_CONSENT_REPLY_EVIDENCE_IMAGES typed consents get a chat
        // screenshot of their own; the meeting's other images stay for the
        // grant's participant list and for objections.
        const imaged = !!message && this.consentRepliesImaged < MAX_CONSENT_REPLY_EVIDENCE_IMAGES;
        // Noted before the write: the write can grant the meeting, and the
        // grant's evidence then adds only who was present.
        if (imaged) {
            this.consentRepliesImaged += 1;
            this.repliesImaged.add(key);
        } else {
            this.repliesImaged.delete(key);
            if (message) log.info(`[consent] no screenshot when ${name} consented: ${MAX_CONSENT_REPLY_EVIDENCE_IMAGES} typed consents already have one`);
        }
        const record = await this.recordEvent(event);
        this.noteHeardRecorded(heard, record);
        if (imaged && message) {
            // Each typed consent gets its own chat screenshot, scrolled to that
            // reply, with the message as read: a single image taken when
            // consent is granted cannot show replies that have scrolled away.
            const eventId = recordedEventId(record, event);
            this.queueEvidence(`when ${name} consented`, true, {
                eventId,
                replyText: text,
                message,
                only: 'chat',
            });
        }
        if (record && !this.held) return;
        if (record && this.eachParticipant) {
            const waiting = waitingFor(record).filter((name) => normalizeParticipantName(name) !== whoKey);
            if (waiting.length > 0) await this.say([`Thank you, ${who}. Still waiting for ${describeWaiting(waiting)}.`]);
        }
    }

    private async onObjection(
        name: string,
        key: string,
        event: RecordEventInput,
        message?: ReplyMessage,
        heard?: HeardReply,
    ): Promise<void> {
        this.objectionsInFlight.add(event);
        this.localDecisions.set(key, 'objection');
        const signals = event.Signals?.length ? `, ${event.Signals.join(' and ')}` : '';
        log.always(`[consent] objection from ${JSON.stringify(name)} (${event.Source ?? 'chat'}${signals}): capture stops`);
        // At once: nothing waits on the API.
        if (!this.held) {
            this.held = true;
            if (this.deps.capture.isOn()) this.deps.capture.hold();
        }
        const leave = this.settings.leaveOnObjection;
        // Decided now, so a VP about to leave never starts listening for
        // replies it would not stay for.
        const leaveNow = leave && !this.leaving && !!this.io;
        if (leaveNow) this.leaving = true;
        this.syncListening();
        await this.stopVideo();
        await this.writeDetail('Not recording: a participant objected to recording.');
        // A sender the platform did not show cannot withdraw by replying (a
        // consent needs a sender), so no such way is offered to them.
        const resume = name === UNKNOWN_SENDER ? '' : ` ${this.resumeLine(name)}`;
        await this.say([
            `${name} objected. Live Meeting Assistant has stopped recording and transcribing this meeting.` +
                (leave ? ' It will now leave the meeting.' : resume),
        ]);
        const recorded = await this.recordEvent(event, true);
        // The caption line's image is queued first, so a leave waits for it too.
        this.noteHeardRecorded(heard, recorded);
        const check = checkedForEvent(event);
        const evidence = this.queueEvidence(`when ${name} objected`, check, {
            message,
            eventId: heard?.eventId ?? recordedEventId(recorded, event),
            replyText: check ? event.Text : undefined,
        });
        if (leaveNow) await this.leaveAfterObjection(name, evidence);
    }

    /**
     * The goodbye and the leave after an objection, whatever its source, with
     * Virtual Participant leaves after an objection on: once the objection's
     * screenshots are stored (or after 30 s), the exit messages, then the
     * platform's leave. Called once per meeting, by whoever set `leaving`.
     */
    private async leaveAfterObjection(objector: string, evidence: Promise<unknown>): Promise<void> {
        await Promise.race([evidence, this.sleep(30_000)]);
        if (this.stopped || !this.io) return;
        await this.say(this.deps.exitMessages());
        this.io.leave(objector);
    }

    /**
     * How the objector can let capture continue, in the one form the notice's
     * reply line gives ("LMA, <phrase>"), by the routes this VP reads: typed
     * or said, typed only where spoken replies are not read, and said only
     * where the platform shows no chat sender.
     */
    private resumeLine(name: string): string {
        const [phrase] = this.firstPhrases();
        if (!this.readsSpokenReplies) return `If ${name} types "LMA, ${phrase}" in this chat, it can continue.`;
        if (this.io?.sendersHidden) return `If ${name} says "LMA, ${phrase}", it can continue.`;
        return `If ${name} types or says "LMA, ${phrase}", it can continue.`;
    }

    /**
     * Records a reply, or keeps it to record later: before consent has
     * started, and after a write that failed. A kept objection holds capture
     * (see setGate) until it is on the record, so a record that does not show
     * it yet never releases capture.
     */
    private async recordEvent(event: RecordEventInput, objectionHandledHere = false): Promise<ConsentRecord | null> {
        if (event.Decision === 'objection') this.objectionsInFlight.add(event);
        if (!this.started) {
            this.pendingEvents.push(event);
            this.objectionsInFlight.delete(event);
            return null;
        }
        const key = normalizeParticipantName(event.ParticipantName);
        const record = await this.callApi(
            (api) => api.recordEvent(event),
            (answer) => {
                // On the record now, before the answer is applied.
                this.objectionsInFlight.delete(event);
                if (!objectionHandledHere) return;
                // Only this participant's objections: one entered on the
                // meeting page at the same moment is still acknowledged.
                for (const e of answer.Events ?? []) {
                    if (e.Decision === 'objection' && e.EventId && normalizeParticipantName(e.ParticipantName) === key) {
                        this.handledObjections.add(e.EventId);
                    }
                }
            },
        );
        if (!record) {
            const attempts = (this.eventAttempts.get(event) ?? 0) + 1;
            this.eventAttempts.set(event, attempts);
            // An objection is never given up on; a consent is, after a while,
            // and the participant can reply again.
            if (event.Decision === 'objection' || attempts < MAX_CONSENT_RECORD_ATTEMPTS) {
                this.pendingEvents.push(event);
            } else {
                log.error(`[consent] gave up recording consent from ${JSON.stringify(event.ParticipantName)}`);
                this.localDecisions.delete(normalizeParticipantName(event.ParticipantName));
            }
        }
        this.objectionsInFlight.delete(event);
        return record;
    }

    private async flushPendingEvents(): Promise<void> {
        const events = this.pendingEvents.splice(0, this.pendingEvents.length);
        // Still awaiting the record while the ones before them are written.
        for (const event of events) if (event.Decision === 'objection') this.objectionsInFlight.add(event);
        for (const event of events) await this.recordEvent(event, event.Decision === 'objection');
    }

    /**
     * Whether an objection read here is not on the record yet: kept to record
     * later, or read and not yet answered. From the moment it is read, so a
     * record answer that was already on its way, and does not hold it yet,
     * cannot release capture.
     */
    private get objectionAwaitingRecord(): boolean {
        return this.objectionsInFlight.size > 0 || this.pendingEvents.some((event) => event.Decision === 'objection');
    }

    // ─── Roster ──────────────────────────────────────────────────────────────

    /** The attendee count, VP included, from the handler's existing attendee tracking. */
    noteAttendeeCount(count: number): void {
        if (!this.active) return;
        this.countReadings.push(this.clock());
        if (this.countReadings.length > COUNT_READINGS_MEASURED) this.countReadings.shift();
        const change = this.roster.noteCount(count, this.record?.Status === 'granted');
        if (!change) return;
        if (change === 'left') {
            // Who left is not known, so no earlier reply vouches for anyone now.
            this.consentReadAt.clear();
        } else {
            // When somebody joins, the names seen before stop counting as present
            // (consent-roster.ts). A participant whose own consent was read just
            // before is seen again: often the newcomer, read before the platform
            // counted them. Only their own name; nobody else is credited.
            // Each reply vouches at this one rise only.
            const now = this.clock();
            const window = this.creditWindowMs;
            for (const [key, read] of this.consentReadAt) {
                if (now - read.at <= window && this.localDecisions.get(key) === 'consent') {
                    this.roster.noteSeen(read.name);
                }
            }
            this.consentReadAt.clear();
        }
        this.scheduleRosterSync();
        if (change === 'joined') this.scheduleNoticeRepost();
    }

    /**
     * How long before a rise of the count a newcomer's chat consent still
     * counts for them: the longest of the latest intervals between readings,
     * plus COUNT_LAG_MARGIN_MS, at most RECENT_CONSENT_REPLY_MS. Until three
     * readings have been seen, or where the handler reports only changes, it is
     * RECENT_CONSENT_REPLY_MS.
     */
    get creditWindowMs(): number {
        if (this.countReadings.length < 3) return RECENT_CONSENT_REPLY_MS;
        let longest = 0;
        for (let i = 1; i < this.countReadings.length; i += 1) {
            longest = Math.max(longest, this.countReadings[i] - this.countReadings[i - 1]);
        }
        return Math.min(RECENT_CONSENT_REPLY_MS, longest + COUNT_LAG_MARGIN_MS);
    }

    /** A name the platform shows as speaking (via the transcription service). */
    noteSpeaker(name: string): void {
        if (!this.active) return;
        if (this.roster.noteSeen(name)) this.scheduleRosterSync();
    }

    /**
     * A name the platform shows on a participant tile now. Counts only for a
     * participant whose consent this VP has read: when somebody joins, the
     * names seen before stop counting as present (consent-roster.ts), and a
     * participant who already consented and is still on screen is seen again
     * here at once, rather than only when they next type or speak. It never
     * adds anyone else, so it cannot shorten who is still awaited.
     */
    noteTilePresent(name: string | null | undefined): void {
        if (!this.active || !name) return;
        if (this.localDecisions.get(normalizeParticipantName(name)) !== 'consent') return;
        if (this.roster.noteSeen(name)) this.scheduleRosterSync();
    }

    private scheduleRosterSync(): void {
        if (this.rosterSyncTimer || this.stopped) return;
        this.rosterSyncTimer = setTimeout(() => {
            this.rosterSyncTimer = null;
            void this.syncRoster();
        }, 2000);
    }

    /** Lists who is present on the record when that has changed. */
    async syncRoster(): Promise<void> {
        if (!this.started || !this.active) return;
        if (this.io?.readRoster) {
            try {
                const change = this.roster.noteRoster(await this.io.readRoster());
                if (change === 'joined') this.scheduleNoticeRepost();
            } catch {
                this.roster.noteRoster(null);
            }
        }
        const names = this.roster.present(this.eachParticipant).slice(0, 250);
        const listed = JSON.stringify(names);
        if (listed === this.lastParticipants) return;
        if (names.length === 0 && this.lastParticipants === null) return;
        this.lastParticipants = listed;
        log.info(`[consent] participants present: ${names.length} (${names.filter((n) => n.startsWith(UNIDENTIFIED_PARTICIPANT)).length} unidentified)`);
        await this.callApi((api) => api.setParticipants(names));
    }

    /** Somebody joined: post the notice again, at most once a minute. */
    private scheduleNoticeRepost(): void {
        if (!this.started || this.noticeRepostTimer || this.stopped || this.chatOff) return;
        const window = this.deps.noticeRepostMs ?? 60_000;
        const wait = Math.max(0, this.lastNoticeAt + window - this.clock());
        this.noticeRepostTimer = setTimeout(() => {
            this.noticeRepostTimer = null;
            if (this.stopped || !this.record?.NoticeText) return;
            // The newcomers are accounted for either way: by this repost, or by a
            // notice that is still being posted (postNotice skips this one then),
            // which reaches the chat while they are in the meeting. Without a
            // notice in the chat yet, this is the first one to reach it, and
            // says nothing about being resent.
            const joined = this.roster.takeJoined();
            const leadIn = this.noticeInFlight || !this.noticePosted ? '' : repostLeadIn(joined);
            void this.postNotice(this.record.NoticeText, true, leadIn);
        }, Math.max(wait, this.deps.noticeRepostMinMs ?? 3000));
    }

    /** One read of the record, for what changed elsewhere (an attestation, an objection on the page). */
    async pollOnce(): Promise<void> {
        // One poll at a time: when the API is slow, ticks that would queue
        // behind the one still running are skipped rather than piled up in
        // front of the chat's own writes.
        if (!this.active || this.polling) return;
        this.polling = true;
        try {
            await this.retryNoticeIfDue();
            if (!this.started) {
                await this.ensureStarted();
                return;
            }
            await this.flushPendingEvents();
            await this.syncRoster();
            await this.callApi(async (api) => (await api.get()).record);
            await this.recordNoticeIfMissing();
        } finally {
            this.polling = false;
        }
    }

    // ─── Evidence ────────────────────────────────────────────────────────────

    /**
     * Screenshots of the chat and the participant list, noted as taken `note`.
     * `check` asks for the vision-model check of the chat screenshot: only
     * for a reply typed in the chat, or for no single reply (the notice, an
     * attestation). A reply said aloud, recorded in LMA or given in advance is
     * not in the chat, and its event (for a spoken reply, with its link to the
     * transcript line) is its evidence; an image taken for one can still be
     * checked from the meeting page. `subject` names the event the images are
     * for, which they are stored against, and the words of a typed reply,
     * scrolled into view before the chat's screenshot.
     */
    private queueEvidence(note: string, check = true, subject: EvidenceSubject = {}): Promise<unknown> {
        const run = (): Promise<void> => this.captureEvidence(note, check, subject);
        const next = this.evidenceChain.then(run, run);
        this.evidenceChain = next;
        return next;
    }

    /**
     * Stores the image of the caption line a spoken reply was read from,
     * against the reply's event, and asks for its check (the evidence check of
     * a caption line, docs/meeting-consent.md). The image holds the matched
     * words and the speaker's name only; the rest of the line is blacked out
     * (caption-reader.ts shootLine).
     */
    private queueCaptionEvidence(heard: HeardReply): void {
        const run = (): Promise<void> => this.storeCaptionEvidence(heard);
        this.evidenceChain = this.evidenceChain.then(run, run);
    }

    private async storeCaptionEvidence(heard: HeardReply): Promise<void> {
        const shot = await (heard.shot ?? Promise.resolve(null)).catch(() => null);
        // Not kept past here either way.
        heard.shot = undefined;
        const what = heard.decision === 'objection' ? 'objected' : 'consented';
        if (!shot) {
            log.info(`[consent] no image of the caption line when ${JSON.stringify(heard.event.ParticipantName)} ${what}: the line was not on screen`);
            return;
        }
        if (!this.started || !heard.eventId) return;
        if (this.evidenceUsed >= MAX_EVIDENCE_IMAGES) {
            log.info(`[consent] no caption line image: this meeting already has ${MAX_EVIDENCE_IMAGES}`);
            return;
        }
        // Consents share the allowance typed consents have, so images stay
        // for the grant's participant list and for objections.
        if (heard.decision === 'consent') {
            if (this.consentRepliesImaged >= MAX_CONSENT_REPLY_EVIDENCE_IMAGES) {
                log.info(`[consent] no caption line image: ${MAX_CONSENT_REPLY_EVIDENCE_IMAGES} consents already have one`);
                return;
            }
            this.consentRepliesImaged += 1;
        }
        const key = consentEvidenceKey(this.deps.callId(), Date.parse(shot.capturedAt) || this.clock(), 'caption');
        try {
            await this.deps.upload(key, shot.image);
        } catch (error) {
            log.warn(`[consent] could not store the caption line image: ${String(error)}`);
            return;
        }
        this.evidenceUsed += 1;
        const record = await this.callApi((api) =>
            api.addEvidence({
                S3Key: key,
                CapturedAt: shot.capturedAt,
                Note: `Caption line when ${heard.captionSpeaker ?? heard.event.ParticipantName} ${what} aloud`,
                EventId: heard.eventId,
                ...(this.ownNames.length ? { OwnNames: this.ownNames } : {}),
            }),
        );
        const evidenceId = record?.Evidence?.find((entry) => entry.S3Key === key)?.EvidenceId;
        log.info(`[consent] evidence stored: ${key}${evidenceId ? ` (${evidenceId})` : ''}`);
        if (evidenceId && this.api) void this.api.verifyEvidence(evidenceId);
    }

    /** Waits for every screenshot queued so far; for tests and for leaving. */
    async evidenceSettled(): Promise<void> {
        await this.evidenceChain;
        await this.apiChain;
    }

    /**
     * Whether an image that will not be checked may be stored. Only where the
     * deployment keeps evidence screenshots: where it does not, an image is
     * deleted once its check is stored, and one that is never checked would
     * outlive that. Not when the setting could not be read.
     */
    private get keepsUncheckedEvidence(): boolean {
        return this.keepEvidenceScreenshots === true;
    }

    /**
     * The names this VP is shown under in the meeting, stored with each image
     * so the evidence check never reads one of its own messages as a reply,
     * whatever the deployment named it.
     */
    private get ownNames(): string[] {
        const names: string[] = [];
        for (const identity of this.deps.ownIdentities) {
            const name = (identity || '').replace(/\s+/g, ' ').trim().slice(0, 100);
            if (name && !names.some((kept) => normalizeParticipantName(kept) === normalizeParticipantName(name))) names.push(name);
        }
        return names.slice(0, MAX_OWN_NAMES);
    }

    private async captureEvidence(note: string, check: boolean, subject: EvidenceSubject): Promise<void> {
        if (!this.io?.screenshots || !this.started) return;
        if (!check && !this.keepsUncheckedEvidence) {
            log.info(`[consent] no screenshot ${note}: evidence screenshots are kept only until checked, and these would not be`);
            return;
        }
        if (this.evidenceUsed >= MAX_EVIDENCE_IMAGES) {
            log.info(`[consent] no screenshot ${note}: this meeting already has ${MAX_EVIDENCE_IMAGES}`);
            return;
        }
        let shots: EvidenceShot[] = [];
        try {
            const focus: EvidenceFocus = {
                ...(subject.replyText ? { replyText: subject.replyText } : {}),
                ...(subject.message ? { replySender: subject.message.sender, replyMessageId: subject.message.meta.id ?? null } : {}),
                ...(subject.only ? { only: subject.only } : {}),
            };
            shots = await this.io.screenshots(focus);
        } catch (error) {
            log.warn(`[consent] could not take screenshots ${note}: ${String(error)}`);
            return;
        }
        for (const shot of shots) {
            if (this.evidenceUsed >= MAX_EVIDENCE_IMAGES) break;
            // The check reads a chat for the notice and the replies; a
            // participant list alone shows neither, so it is never checked.
            const checked = check && shot.view !== 'participants';
            if (!checked && !this.keepsUncheckedEvidence) continue;
            const key = consentEvidenceKey(this.deps.callId(), Date.parse(shot.capturedAt) || this.clock(), shot.view);
            try {
                await this.deps.upload(key, shot.image);
            } catch (error) {
                log.warn(`[consent] could not store the ${shot.view} screenshot: ${String(error)}`);
                continue;
            }
            this.evidenceUsed += 1;
            const what = shot.view === 'participants' ? 'Participant list' : shot.view === 'chat' ? 'Meeting chat' : 'Meeting chat and participants';
            const record = await this.callApi((api) =>
                api.addEvidence({
                    S3Key: key,
                    CapturedAt: shot.capturedAt,
                    Note: `${what} ${note}`,
                    ...(subject.eventId ? { EventId: subject.eventId } : {}),
                    ...(this.ownNames.length ? { OwnNames: this.ownNames } : {}),
                    ...(subject.message && shot.view !== 'participants'
                        ? { ChatMessage: chatMessageEvidence(subject.message, shot.reply?.html) }
                        : {}),
                }),
            );
            const evidenceId = record?.Evidence?.find((entry) => entry.S3Key === key)?.EvidenceId;
            log.info(`[consent] evidence stored: ${key}${evidenceId ? ` (${evidenceId})` : ''}`);
            if (checked && evidenceId && this.api) {
                void this.api.verifyEvidence(evidenceId);
            }
        }
    }
}

/** The record's latest status reason, for logs. */
function latestReason(record: ConsentRecord): string {
    const history = record.StatusHistory ?? [];
    return history.length ? history[history.length - 1].Reason || record.Status || '' : record.Status || '';
}

/**
 * Each participant's deciding reply on the record, attestations left out
 * (lma_consent.latest_replies): the latest one, except that a consent given in
 * advance (source pre_meeting) decides only for a participant with no other
 * reply, so whatever they say in the meeting, an objection above all, decides
 * instead.
 */
export function decidingReplies(record: ConsentRecord): Map<string, ConsentEvent> {
    const latest = new Map<string, ConsentEvent>();
    const advance = new Map<string, ConsentEvent>();
    for (const event of record.Events ?? []) {
        if (event.Source === 'attestation') continue;
        const name = normalizeParticipantName(event.ParticipantName);
        if (!name || (event.Decision !== 'consent' && event.Decision !== 'objection')) continue;
        if (event.Source === 'pre_meeting' && event.Decision === 'consent') advance.set(name, event);
        else latest.set(name, event);
    }
    for (const [name, event] of advance) if (!latest.has(name)) latest.set(name, event);
    return latest;
}

/** Each participant's deciding reply's decision (decidingReplies). */
export function latestDecisions(record: ConsentRecord): Map<string, string> {
    const latest = new Map<string, string>();
    for (const [name, event] of decidingReplies(record)) latest.set(name, event.Decision as string);
    return latest;
}

/**
 * The participants present whose consent on record is one they gave in
 * advance, by the names the record lists them under (display names).
 */
export function coveredInAdvance(record: ConsentRecord | null): string[] {
    if (!record) return [];
    const deciding = decidingReplies(record);
    return (record.Participants ?? []).filter((name) => {
        const event = deciding.get(normalizeParticipantName(name));
        return event?.Source === 'pre_meeting' && event.Decision === 'consent';
    });
}

/** How many attendees covered in advance the line names before it counts the rest. */
const ADVANCE_LINE_NAMES = 10;

/**
 * The line posted with the notice that says which attendees already have
 * consent on record, given in advance, by display name only, and that anyone
 * can still object.
 */
export function advanceConsentLine(names: string[], objectionPhrase: string): string {
    const cleaned = names
        .map((name) => name.replace(/\s+/g, ' ').trim().slice(0, LEAD_IN_NAME_LENGTH).trim())
        .filter((name) => name.length > 0);
    const shown = cleaned.slice(0, ADVANCE_LINE_NAMES);
    const others = cleaned.length - shown.length;
    let who: string;
    if (others > 0) who = `${shown.join(', ')} and ${others} other${others === 1 ? '' : 's'}`;
    else if (shown.length === 1) who = shown[0];
    else who = `${shown.slice(0, -1).join(', ')} and ${shown[shown.length - 1]}`;
    return `Consent given in advance is on record for ${who}. Anyone can still object: "LMA, ${objectionPhrase}".`;
}

/**
 * What the screenshots taken when the record becomes granted were taken for.
 * After an objection, capture resumes on a consent: the latest one recorded
 * after the latest objection names the event ("when Bo Chen consented").
 * Otherwise, in notify, the notice being posted; in opt-in under the
 * each-participant rule, the latest consent on the record, which is the one
 * that completed it, whether it is the first grant or a grant again after a
 * newcomer consented ("when Jeremy Feldman consented"); and under the
 * owner-attests rule, where the owner's attestation grants it, the grant.
 */
export function grantEvidenceNote(record: ConsentRecord, mode: PlannedMode): string {
    return grantEvidenceSubject(record, mode).note;
}

/**
 * The note of grantEvidenceNote, with the consent event it names, if any:
 * the images are stored against that event, and whether they are checked
 * follows how that consent was given (checkedForEvent).
 */
export function grantEvidenceSubject(record: ConsentRecord, mode: PlannedMode): { note: string; event: ConsentEvent | null } {
    const events = (record.Events ?? []).filter((event) => event.Source !== 'attestation');
    let lastObjection = -1;
    events.forEach((event, index) => {
        if (event.Decision === 'objection') lastObjection = index;
    });
    if (lastObjection >= 0) {
        const consents = events.slice(lastObjection + 1).filter((event) => event.Decision === 'consent' && event.ParticipantName);
        const latest = consents.length ? consents[consents.length - 1] : null;
        return latest ? { note: `when ${latest.ParticipantName} consented`, event: latest } : { note: 'when recording resumed', event: null };
    }
    if (mode === 'notify') return { note: 'after the notice was posted', event: null };
    if (record.Rule !== 'owner_attests') {
        const consents = events.filter((event) => event.Decision === 'consent' && event.ParticipantName);
        const latest = consents.length ? consents[consents.length - 1] : null;
        if (latest) return { note: `when ${latest.ParticipantName} consented`, event: latest };
    }
    return { note: 'when consent was granted', event: null };
}

/**
 * The id the record gave `event` once recorded: the latest event on `record`
 * with its participant, decision, source and time. Undefined when it is not
 * there (the write failed, or is still to be retried).
 */
export function recordedEventId(record: ConsentRecord | null, event: RecordEventInput): string | undefined {
    const key = normalizeParticipantName(event.ParticipantName);
    const source = event.Source ?? 'chat';
    const found = (record?.Events ?? [])
        .filter(
            (e) =>
                e.EventId &&
                normalizeParticipantName(e.ParticipantName) === key &&
                e.Decision === event.Decision &&
                (e.Source ?? 'chat') === source &&
                // Compared as instants: the API may write the time back in another form.
                (!event.OccurredAt || !e.OccurredAt || Date.parse(e.OccurredAt) === Date.parse(event.OccurredAt)),
        )
        .pop();
    return found?.EventId ?? undefined;
}

const VOICE_LABEL = /\s*\(spk_\d+\)$/;

/**
 * The link of a spoken reply to the transcript line it was read from, or none.
 *
 * Only when the line's speaker as stored, without the speech engine's voice
 * label, is the reply's participant (`key`, normalised as replies are): the
 * reply and the line were attributed together, so a line named after anybody
 * else -- an Amazon Transcribe result whose rows were named over a narrower
 * span than the reply, a placeholder -- is no evidence of who replied, and the
 * reply is recorded unlinked. The resolver applies the same rule.
 */
export function speakerLinkFor(
    line: UtteranceLine | undefined,
    key: string,
): RecordEventInput['SpeakerLink'] | undefined {
    if (!line || !line.segmentId || !key) return undefined;
    const speaker = line.speaker.trim();
    if (!speaker || normalizeParticipantName(speaker.replace(VOICE_LABEL, '').slice(0, 100)) !== key) return undefined;
    return { SegmentId: line.segmentId, Channel: line.channel, Speaker: speaker };
}

/**
 * The link of a chat reply to the transcript speaker who sent it, or none.
 *
 * By the platform's own participant id alone (basis `platform_identity`):
 * the speaker most recently written with the chat sender's id, when a row of
 * speech has carried it and that speaker's rows carried no other id
 * (platform-speakers.ts). Names are not compared. Only Teams through Azure
 * Communication Services and the Zoom Meeting SDK give a sender id; every
 * other join's chat replies are recorded unlinked. While capture is held
 * (opt-in, before consent) no row is written, so a reply then is unlinked.
 */
export function platformIdentityLinkFor(senderId: string | undefined): RecordEventInput['SpeakerLink'] | undefined {
    const found = platformSpeakerFor(senderId);
    if (!senderId || !found) return undefined;
    return { Basis: 'platform_identity', PlatformParticipantId: senderId, Channel: found.channel, Speaker: found.speaker };
}

/** Whether a display name reads as one of the participant list's placeholders, or the unknown sender. */
export function isPlaceholderName(name: string): boolean {
    return normalizeParticipantName(name).startsWith(normalizeParticipantName(UNIDENTIFIED_PARTICIPANT));
}

/** Who on the record's participant list has not consented. */
export function waitingFor(record: ConsentRecord): string[] {
    const latest = latestDecisions(record);
    return (record.Participants ?? []).filter((name) => latest.get(normalizeParticipantName(name)) !== 'consent');
}

/** "Ana Silva, Bo Chen and 2 unidentified participants". */
export function describeWaiting(names: string[]): string {
    const named = names.filter((name) => !name.startsWith(UNIDENTIFIED_PARTICIPANT));
    const unnamed = names.length - named.length;
    const parts = [...named];
    if (unnamed > 0) parts.push(`${unnamed} unidentified participant${unnamed === 1 ? '' : 's'}`);
    if (parts.length <= 1) return parts[0] || 'the participants present';
    return `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`;
}

/** Longest display name a re-posted notice's lead-in repeats. */
const LEAD_IN_NAME_LENGTH = 60;

/** How many newcomers a re-posted notice's lead-in names before it counts the rest. */
const LEAD_IN_NAMES = 3;

/**
 * The line a notice posted again because somebody joined starts with, so the
 * people already in the meeting can tell it is for the newcomers and not a
 * second request to them. Names the newcomers where the platform's list gave
 * their names (`names`, in the order they joined), and says only that somebody
 * new was detected where it gave a count alone.
 */
export function repostLeadIn(names: string[]): string {
    const cleaned = names
        .map((name) => name.replace(/\s+/g, ' ').trim().slice(0, LEAD_IN_NAME_LENGTH).trim())
        .filter((name) => name.length > 0);
    if (cleaned.length === 0) return 'New participant(s) detected - resending the consent notice.';
    const shown = cleaned.slice(0, LEAD_IN_NAMES);
    const others = cleaned.length - shown.length;
    let who: string;
    if (others > 0) who = `${shown.join(', ')} and ${others} other${others === 1 ? '' : 's'}`;
    else if (shown.length === 1) who = shown[0];
    else who = `${shown.slice(0, -1).join(', ')} and ${shown[shown.length - 1]}`;
    return `${who} joined - resending the consent notice.`;
}
