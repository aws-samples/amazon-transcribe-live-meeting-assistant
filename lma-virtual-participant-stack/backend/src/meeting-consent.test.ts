/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Virtual Participant's consent flow (meeting-consent.ts), per mode and
 * rule, against a fake consent API that decides the record's status the way
 * the meeting consent resolver does (lma_consent.evaluate), with the capture
 * switch, the chat, the screenshots and the uploads recorded.
 *
 * What is not covered here: each platform's chat and attendee scraping in a
 * live meeting, and the AI stack's own resolver, which its Python suites test.
 */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import type { AddEvidenceInput, ConsentApi, ConsentRecord, RecordEventInput, StartConsentInput } from './consent-api.js';
import type { EvidenceFocus, EvidenceShot, RevealedReply } from './consent-evidence.js';
import { ConsentApiError } from './consent-api.js';
import {
    CHAT_OFF_DETAIL,
    NOTICE_CHAT_OFF_DETAIL,
    NOTICE_NOT_POSTED_DETAIL,
    NOTICE_PENDING_DETAIL,
    ConsentFlowDeps,
    DEFAULT_CONSENT_SETTINGS,
    MAX_CONSENT_REPLY_EVIDENCE_IMAGES,
    MAX_EVIDENCE_IMAGES,
    MAX_NOTICE_ATTEMPTS,
    MeetingConsentFlow,
    NOTICE_RETRY_MS,
    COUNT_LAG_MARGIN_MS,
    RECENT_CONSENT_REPLY_MS,
    CHAT_ONLY_REPLY_LINE,
    PARTICIPANT_LIST_LOST_DETAIL,
    REPLY_LINE,
    SPOKEN_REPLY_LINE,
    describeWaiting,
    effectiveConsentSettings,
    checkedForEvent,
    grantEvidenceNote,
    grantEvidenceSubject,
    recordedEventId,
    planConsent,
    repostLeadIn,
    speakerLinkFor,
    UNKNOWN_SENDER,
    SIGNAL_MATCH_MS,
    CAPTION_CONSENT_WAIT_MS,
    SPEAKER_DISAGREEMENT_MS,
    advanceConsentLine,
    coveredInAdvance,
    latestDecisions,
    chatMessageEvidence,
    sdkChatMeta,
    MAX_MESSAGE_SNIPPET_LENGTH,
} from './meeting-consent.js';
import { createHash } from 'node:crypto';
import { notePlatformSpeaker, resetPlatformSpeakers } from './platform-speakers.js';
import { normalizeParticipantName, renderNotice } from './consent-matcher.js';
import { noteParticipantSeen, UNIDENTIFIED_PARTICIPANT } from './consent-roster.js';
import { ConsentListener, HeardResult, ListenerEngines } from './consent-listener.js';
import { kinesisStreamManager } from './kinesis-stream.js';
import { setLogLevel, setLogSink } from './logger.js';
import { consentHelpLine } from './consent-help.js';

// ─── A fake API with the resolver's rules ───────────────────────────────────

function evaluate(record: ConsentRecord): { status: string; allowed: boolean } {
    if (record.Mode === 'off') return { status: 'not_required', allowed: true };
    const latest = new Map<string, string>();
    for (const event of record.Events ?? []) {
        if (event.Source === 'attestation') continue;
        latest.set(normalizeParticipantName(event.ParticipantName), event.Decision as string);
    }
    if ([...latest.values()].includes('objection')) return { status: 'objected', allowed: false };
    if (record.Mode === 'notify') return { status: record.NoticePostedAt ? 'granted' : 'pending', allowed: true };
    // An opt-in meeting is granted once its rule is met and its notice is recorded as posted.
    const granted = (met: boolean) =>
        met && (record.NoticePostedAt || grantsWithoutNotice) ? { status: 'granted', allowed: true } : { status: 'pending', allowed: false };
    if (record.Rule === 'owner_attests') return granted(!!record.Attestation);
    const present = (record.Participants ?? []).map(normalizeParticipantName);
    if (present.length === 0) return { status: 'pending', allowed: false };
    return granted(present.every((name) => latest.get(name) === 'consent'));
}

/** Set by a test to answer as a resolver that grants opt-in without the notice on record. */
let grantsWithoutNotice = false;

class FakeApi implements ConsentApi {
    record: ConsentRecord | null = null;
    calls: string[] = [];
    starts: StartConsentInput[] = [];
    verified: string[] = [];
    notCreatedFor = 0;
    refuseChoice = false;
    /** A notice of the meeting's own, put on the record when consent starts. */
    customNotice: string | undefined;
    private id = 0;

    constructor(
        private readonly deployment: { mode: string; rule: string },
        private readonly owner = 'ana',
    ) {}

    private write(change: (record: ConsentRecord) => void): ConsentRecord {
        const record = this.record as ConsentRecord;
        change(record);
        const { status, allowed } = evaluate(record);
        record.Status = status;
        record.CaptureAllowed = allowed;
        record.Version = (record.Version ?? 0) + 1;
        return JSON.parse(JSON.stringify(record));
    }

    async start(input: StartConsentInput): Promise<ConsentRecord | null> {
        this.calls.push('start');
        this.starts.push(input);
        if (this.notCreatedFor > 0) {
            this.notCreatedFor -= 1;
            throw new ConsentApiError('no meeting m-1', 'BadRequestError');
        }
        if (this.refuseChoice && input.Mode) throw new ConsentApiError('this deployment does not allow a meeting to use less consent than its default (notify)', 'Lambda:Unhandled');
        if (this.record) return JSON.parse(JSON.stringify(this.record));
        const mode = input.Mode ?? this.deployment.mode;
        this.record = {
            Mode: mode,
            Rule: mode === 'opt_in' ? input.Rule ?? this.deployment.rule : null,
            // Rendered from the deployment's notice text, as the resolver does,
            // unless the meeting's consent was started with a notice of its own.
            NoticeText:
                this.customNotice ??
                renderNotice(mode === 'opt_in' ? DEFAULT_CONSENT_SETTINGS.optInNoticeText : DEFAULT_CONSENT_SETTINGS.notifyNoticeText, {
                    lmaUser: input.LmaUser ?? '',
                    meeting: input.MeetingName ?? '',
                    consentPhrase: 'I consent',
                    objectionPhrase: 'I object',
                }) + (input.IncludesVideo ? ` ${DEFAULT_CONSENT_SETTINGS.videoNoticeText}` : ''),
            Participants: [],
            Events: [],
            Evidence: [],
            Version: 0,
        };
        return this.write(() => {});
    }

    async get() {
        this.calls.push('get');
        return {
            record: this.record ? JSON.parse(JSON.stringify(this.record)) : null,
            captureAllowed: this.record?.CaptureAllowed === true,
            settings: {
                ConsentPhrases: ['I consent', 'I agree'],
                ObjectionPhrases: ['I object', 'I do not consent', 'stop recording'],
                ...(this.keepEvidence === undefined ? {} : { KeepEvidenceScreenshots: this.keepEvidence }),
            },
        };
    }

    /** The section's Keep evidence screenshots as the API answers it; undefined leaves it out. */
    keepEvidence: boolean | undefined = true;

    noticeTexts: string[] = [];

    async recordNotice(text: string): Promise<ConsentRecord | null> {
        this.calls.push('recordNotice');
        this.noticeTexts.push(text);
        return this.write((record) => {
            record.NoticePostedAt = record.NoticePostedAt ?? '2026-11-02T10:00:00.000Z';
        });
    }

    async setParticipants(names: string[]): Promise<ConsentRecord | null> {
        this.calls.push(`setParticipants:${names.join('|')}`);
        return this.write((record) => {
            record.Participants = names;
        });
    }

    events: RecordEventInput[] = [];

    async recordEvent(input: RecordEventInput): Promise<ConsentRecord | null> {
        this.calls.push(`recordEvent:${input.ParticipantName}:${input.Decision}`);
        // As sent: the flow may add a signal to its own copy later.
        this.events.push({ ...input, ...(input.Signals ? { Signals: [...input.Signals] } : {}) });
        if (input.ConfirmsEventId) {
            // As the resolver does: the signals are added to the reply on the record.
            return this.write((record) => {
                const event = (record.Events ?? []).find(
                    (e) => e.EventId === input.ConfirmsEventId && e.Source === 'voice' && e.Decision === input.Decision,
                );
                if (!event) return;
                const same = normalizeParticipantName(event.ParticipantName) === normalizeParticipantName(input.ParticipantName);
                const merged = ['listening', 'captions'].filter((s) => [...(event.Signals ?? []), ...(input.Signals ?? [])].includes(s));
                if (!same && !(input.ListeningSpeakerDiffered && (input.Signals ?? []).includes('captions'))) return;
                event.Signals = merged;
                if (input.ListeningSpeakerDiffered) (event as { ListeningSpeakerDiffered?: boolean }).ListeningSpeakerDiffered = true;
                if (!same) event.ParticipantName = input.ParticipantName;
            });
        }
        return this.write((record) => {
            record.Events = [
                ...(record.Events ?? []),
                {
                    EventId: `e${++this.id}`,
                    ParticipantName: input.ParticipantName,
                    Decision: input.Decision,
                    Source: input.Source ?? 'chat',
                    Text: input.Text,
                    ...(input.Signals ? { Signals: [...input.Signals] } : {}),
                },
            ];
        });
    }

    notes: string[] = [];

    /** Every addEvidence input, and the focus each set of screenshots was taken with. */
    evidenceInputs: AddEvidenceInput[] = [];
    focuses: EvidenceFocus[] = [];

    async addEvidence(input: AddEvidenceInput): Promise<ConsentRecord | null> {
        this.evidenceInputs.push(input);
        this.calls.push(`addEvidence:${input.S3Key.split('-').slice(-2, -1)[0]}`);
        this.notes.push(input.Note ?? '');
        return this.write((record) => {
            record.Evidence = [...(record.Evidence ?? []), { EvidenceId: `v${++this.id}`, S3Key: input.S3Key }];
        });
    }

    async verifyEvidence(evidenceId: string): Promise<void> {
        this.verified.push(evidenceId);
    }

    /** What the meeting page does: the owner attests, or a signed-in user records an objection. */
    attest(): void {
        this.write((record) => {
            record.Attestation = { AttestedBy: this.owner };
            record.Events = [...(record.Events ?? []), { EventId: `e${++this.id}`, ParticipantName: this.owner, Decision: 'consent', Source: 'attestation' }];
        });
    }

    objectFromPage(name: string): void {
        this.write((record) => {
            record.Events = [...(record.Events ?? []), { EventId: `e${++this.id}`, ParticipantName: name, Decision: 'objection', Source: 'ui' }];
        });
    }
}

// ─── The rest of the VP, recorded ───────────────────────────────────────────

interface Harness {
    flow: MeetingConsentFlow;
    api: FakeApi;
    chat: string[];
    details: string[];
    uploads: string[];
    log: string[];
    capture: { on: boolean; releases: number; holds: number; video: string[]; listening: boolean };
    left: string[];
    /** How many screenshots had been stored each time the VP left. */
    uploadsWhenLeft: number[];
    settle: () => Promise<void>;
    /** Moves the flow's clock on. */
    advance: (ms: number) => void;
}

async function harness(options: {
    deployment?: Record<string, unknown>;
    choice?: { mode?: string; rule?: string } | null;
    api?: FakeApi;
    screenshots?: boolean;
    stopVideo?: () => Promise<void>;
    onSleep?: () => void;
    chat?: string[];
    readRoster?: () => Promise<string[] | null>;
    noticeRepostMinMs?: number;
    sendersHidden?: boolean;
    /** Called when the flow starts or stops listening for spoken replies. */
    listen?: (on: boolean) => void;
    /** The Meeting Consent section cannot be read before joining. */
    sectionUnreadable?: boolean;
    /** True when the platform cannot post these messages now (its sendMessages answers false). */
    sendFails?: (messages: string[]) => boolean;
    /** Called as the flow sends the meeting's START event. */
    onCreateMeeting?: () => void;
    chatTurnedOff?: () => boolean;
    /** This VP records the meeting's video. */
    videoRecorded?: boolean;
    /** The flow's sleep; by default every wait is over at once. */
    sleep?: (ms: number) => Promise<void>;
    /** Asked before each screenshot is taken; the screenshot waits for what it answers. */
    screenshotsWait?: () => Promise<void> | void;
    /** What the reply's screenshot found of its message element. */
    revealed?: RevealedReply | null;
    /** Given the flow's record poll (`every`) as it is registered, for the test to run. */
    onPoll?: (poll: () => void) => void;
    /** Gives the flow a live view, whose holds and allows go to the log after an `attach` entry. */
    liveView?: boolean;
    /** The live view's first hold fails, as a VNC server that did not answer. */
    liveViewHoldFailsOnce?: boolean;
} = {}): Promise<Harness> {
    const deployment = effectiveConsentSettings(options.deployment ?? { mode: 'notify' });
    const api = options.api ?? new FakeApi({ mode: deployment.mode, rule: deployment.rule });
    const chat: string[] = options.chat ?? [];
    const details: string[] = [];
    const uploads: string[] = [];
    const log: string[] = [];
    const left: string[] = [];
    const uploadsWhenLeft: number[] = [];
    const capture = { on: true, releases: 0, holds: 0, video: [] as string[], listening: false };
    let now = Date.parse('2026-11-02T10:00:00.000Z');
    const deps: ConsentFlowDeps = {
        clock: () => now,
        markJoined: async () => {
            log.push('markJoined');
        },
        capture: {
            isOn: () => capture.on,
            hold: () => {
                capture.on = false;
                capture.holds += 1;
                log.push('hold');
            },
            release: () => {
                capture.on = true;
                capture.releases += 1;
                log.push('release');
            },
            startVideo: async () => {
                capture.video.push('start');
            },
            stopVideo: async () => {
                capture.video.push('stop');
                await options.stopVideo?.();
            },
            listen: (on) => {
                capture.listening = on;
                log.push(on ? 'listen:on' : 'listen:off');
                options.listen?.(on);
            },
        },
        api: () => api,
        setStatusDetail: async (detail) => {
            details.push(detail ?? '(cleared)');
        },
        createMeeting: async () => {
            log.push('createMeeting');
            options.onCreateMeeting?.();
        },
        upload: async (key) => {
            uploads.push(key);
        },
        callId: () => 'Weekly sync-2026-11-02',
        videoRecorded: () => options.videoRecorded === true,
        lmaUser: 'Ana Silva',
        meetingName: 'Weekly sync',
        ownIdentities: ['LMA (Ana Silva)', 'LMA'],
        startMessages: () => ['Live Meeting Assistant started.'],
        exitMessages: () => ['Live Meeting Assistant has left the room.'],
        sleep:
            options.sleep ??
            (async () => {
                options.onSleep?.();
            }),
        every: options.onPoll
            ? (fn) => {
                  options.onPoll?.(fn);
                  return () => {};
              }
            : undefined,
        startRetryMs: 0,
        noticeRepostMs: 0,
        noticeRepostMinMs: options.noticeRepostMinMs,
        liveView: options.liveView
            ? {
                  hold: async () => {
                      if (options.liveViewHoldFailsOnce && !log.includes('liveView:hold-failed')) {
                          log.push('liveView:hold-failed');
                          throw new Error('x11vnc did not answer');
                      }
                      log.push('liveView:hold');
                  },
                  allow: async () => {
                      log.push('liveView:allow');
                  },
              }
            : undefined,
    };
    const flow = new MeetingConsentFlow(deps);
    await flow.prepare(
        async () => options.choice ?? null,
        async () => {
            if (options.sectionUnreadable) throw new Error('the section cannot be read');
            return options.deployment ?? { mode: 'notify' };
        },
    );
    capture.on = !flow.held;
    if (options.liveView) log.push('attach');
    flow.attach({
        sendMessages: async (messages) => {
            // A platform whose chat cannot be posted in answers false, and nothing reaches the chat.
            if (options.sendFails?.(messages)) return false;
            chat.push(...messages);
            return true;
        },
        screenshots:
            options.screenshots === false
                ? undefined
                : async (focus?: EvidenceFocus) => {
                      api.focuses.push(focus ?? {});
                      await options.screenshotsWait?.();
                      // As captureMeetingPanels: one panel when the focus asks for one.
                      const shots: EvidenceShot[] = [
                          {
                              view: 'chat',
                              image: Buffer.from('chat'),
                              capturedAt: '2026-11-02T10:01:00.000Z',
                              ...(focus?.replyText ? { reply: options.revealed ?? null } : {}),
                          },
                          { view: 'participants', image: Buffer.from('list'), capturedAt: '2026-11-02T10:01:01.000Z' },
                      ];
                      return shots.filter((shot) => !focus?.only || shot.view === focus.only);
                  },
        readRoster: options.readRoster,
        sendersHidden: options.sendersHidden,
        chatTurnedOff: options.chatTurnedOff,
        leave: (name) => {
            left.push(name);
            uploadsWhenLeft.push(uploads.length);
        },
    });
    const settle = async () => {
        await flow.begun;
        await flow.evidenceSettled();
        await flow.evidenceSettled();
        await flow.videoSettled();
        await flow.liveViewSettled();
    };
    await settle();
    return {
        flow,
        api,
        chat,
        details,
        uploads,
        log,
        capture,
        left,
        uploadsWhenLeft,
        settle,
        advance: (ms) => (now += ms),
    };
}

// ─── Planning ───────────────────────────────────────────────────────────────

test('the meeting runs in the deployment mode unless it chose another the deployment allows', () => {
    const notify = effectiveConsentSettings({ mode: 'notify' });
    assert.equal(planConsent(null, notify).mode, 'notify');
    assert.deepEqual(planConsent({ mode: 'opt_in', rule: 'owner_attests' }, notify).requested, { Mode: 'opt_in', Rule: 'owner_attests' });
    const strict = effectiveConsentSettings({ mode: 'opt_in', consentRule: 'each_participant', allowPerMeetingOverride: false });
    const lessStrict = planConsent({ mode: 'notify' }, strict);
    assert.equal(lessStrict.mode, 'opt_in', 'a less strict choice is not allowed');
    assert.deepEqual(lessStrict.requested, {});
    assert.equal(planConsent({ mode: 'off' }, effectiveConsentSettings({ mode: 'notify' })).mode, 'off', 'allowed by default');
});

test('settings that cannot be read leave the mode unknown unless the meeting chose opt-in', () => {
    assert.equal(planConsent(null, null).mode, 'unknown');
    assert.equal(planConsent({ mode: 'off' }, null).mode, 'unknown');
    assert.equal(planConsent({ mode: 'opt_in', rule: 'owner_attests' }, null).mode, 'opt_in');
});

test('a section value of the wrong type is the default', () => {
    const settings = effectiveConsentSettings({ mode: 'sometimes', consentRule: 7, consentPhrases: '', leaveOnObjection: 'yes' });
    assert.equal(settings.mode, 'off');
    assert.equal(settings.rule, 'each_participant');
    assert.deepEqual(settings.consentPhrases, ['I consent', 'I agree', 'I accept']);
    assert.equal(settings.leaveOnObjection, false);
});

// ─── Off ────────────────────────────────────────────────────────────────────

test('mode off runs no flow: nothing is posted, nothing is called, capture is untouched', async () => {
    const h = await harness({ deployment: { mode: 'off' } });
    assert.equal(h.flow.active, false);
    assert.deepEqual(h.chat, []);
    assert.deepEqual(h.api.calls, []);
    assert.equal(h.capture.holds, 0);
    assert.equal(await h.flow.handleChat('Bo Chen', 'I object'), false);
});

test('an unreadable setting that turns out to be off releases capture once the API answers', async () => {
    const events: string[] = [];
    const api = new FakeApi({ mode: 'off', rule: 'each_participant' });
    const flow = new MeetingConsentFlow({
        capture: {
            isOn: () => false,
            hold: () => events.push('hold'),
            release: () => events.push('release'),
            startVideo: async () => {
                events.push('startVideo');
            },
            stopVideo: async () => {},
        },
        api: () => api,
        setStatusDetail: async () => {},
        createMeeting: async () => {
            events.push('createMeeting');
        },
        upload: async () => {},
        callId: () => 'c',
        lmaUser: 'Ana',
        meetingName: 'm',
        ownIdentities: [],
        startMessages: () => ['started'],
        exitMessages: () => [],
        sleep: async () => {},
    });
    const result = await flow.prepare(
        async () => null,
        async () => {
            throw new Error('table unreadable');
        },
    );
    assert.deepEqual(result, { holdCapture: true, deferVideo: true });
    assert.equal(flow.plan.mode, 'unknown');
    flow.attach({ sendMessages: async () => true, leave: () => {} });
    await flow.begun;
    assert.deepEqual(events, ['hold', 'createMeeting', 'release']);
    assert.equal(flow.active, false);
});

test("a meeting choice that cannot be read withholds capture until it is read, then is used", async () => {
    const events: string[] = [];
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    let readable = false;
    const flow = new MeetingConsentFlow({
        capture: {
            isOn: () => false,
            hold: () => events.push('hold'),
            release: () => events.push('release'),
            startVideo: async () => {},
            stopVideo: async () => {},
        },
        api: () => api,
        setStatusDetail: async () => {},
        createMeeting: async () => {},
        upload: async () => {},
        callId: () => 'c',
        lmaUser: 'Ana',
        meetingName: 'm',
        ownIdentities: [],
        startMessages: () => ['started'],
        exitMessages: () => [],
        sleep: async () => {},
        startAttempts: 2,
    });
    const readChoice = async () => {
        if (!readable) throw new Error('AppSync unavailable');
        return { mode: 'opt_in', rule: 'owner_attests' };
    };
    const result = await flow.prepare(readChoice, async () => ({ mode: 'notify' }));
    assert.equal(flow.plan.mode, 'unknown', 'not the deployment notify: the meeting may have chosen opt-in');
    assert.deepEqual(result, { holdCapture: true, deferVideo: true });
    flow.attach({ sendMessages: async () => true, leave: () => {} });
    await flow.begun;
    assert.deepEqual(api.starts, [], 'consent is not started with a choice that may be wrong');
    readable = true;
    await flow.pollOnce();
    assert.deepEqual(api.starts[0], { Mode: 'opt_in', Rule: 'owner_attests', LmaUser: 'Ana', MeetingName: 'm' });
    assert.equal(api.record?.Mode, 'opt_in');
    assert.deepEqual(events, ['hold'], 'still withheld: the owner has not attested');
    flow.stop();
});

// ─── Notify ─────────────────────────────────────────────────────────────────

test('notify: capture runs from the start, the notice is posted and recorded, and evidence is kept', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(h.capture.holds, 0);
    assert.equal(h.capture.on, true);
    assert.ok(h.chat.some((m) => m.includes('If you do not agree, say so')), 'the notice is in the chat');
    assert.ok(h.api.calls.includes('recordNotice'));
    assert.equal(h.api.record?.Status, 'granted');
    assert.equal(h.uploads.length, 2, 'chat and participant list');
    for (const key of h.uploads) assert.match(key, /^lma-consent-evidence\/Weekly_sync_2026_11_02\/.+-(chat|participants)-[0-9a-f]{6}\.jpg$/);
    assert.equal(h.api.verified.length, 1, 'only the chat screenshot is checked');
});

test('notify: an objection stops capture at once, is recorded, acknowledged and evidenced', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const before = h.uploads.length;
    assert.equal(await h.flow.handleChat('Bo Chen', 'I object'), true);
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(h.log.includes('hold'));
    assert.ok(h.api.calls.includes('recordEvent:Bo Chen:objection'));
    assert.ok(h.chat.some((m) => m.startsWith('Bo Chen objected.')));
    assert.equal(h.uploads.length, before + 2);
    assert.deepEqual(h.capture.video, ['stop'], 'the screen recording stops for the rest of the meeting');
    assert.equal(h.api.record?.Status, 'objected');
    assert.match(h.details[h.details.length - 1], /^Not recording/);
    assert.deepEqual(h.left, [], 'stays by default');
});

test('an objection is acknowledged, recorded and evidenced without waiting for the screen recording to be finalised', async () => {
    let finishVideo: () => void = () => {};
    const videoDone = new Promise<void>((resolve) => {
        finishVideo = resolve;
    });
    const h = await harness({ deployment: { mode: 'notify' }, stopVideo: () => videoDone });
    const before = h.uploads.length;
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.flow.evidenceSettled();
    assert.equal(h.capture.on, false);
    assert.ok(h.chat.some((m) => m.startsWith('Bo Chen objected.')));
    assert.ok(h.api.calls.includes('recordEvent:Bo Chen:objection'));
    assert.equal(h.uploads.length, before + 2);
    assert.deepEqual(h.capture.video, ['stop'], 'begun, still finalising');
    finishVideo();
    await h.flow.videoSettled();
});

test('a record answer already on its way when an objection is read does not release capture', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, true);
    const releases = h.capture.releases;
    // A read that starts now answers from the record as it is now: allowed.
    const get = h.api.get.bind(h.api);
    let answer: () => void = () => {};
    const held = new Promise<void>((resolve) => {
        answer = resolve;
    });
    h.api.get = async () => {
        const state = await get();
        await held;
        return state;
    };
    const poll = h.flow.pollOnce();
    await new Promise((resolve) => setTimeout(resolve, 10));
    h.advance(10_000);
    const objection = h.flow.handleChat('Cy Diaz', 'I object');
    await new Promise((resolve) => setTimeout(resolve, 10));
    answer();
    await poll;
    await objection;
    await h.settle();
    assert.equal(h.capture.releases, releases, 'the earlier answer did not release capture');
    assert.equal(h.capture.on, false);
    assert.equal(h.api.record?.Status, 'objected');
});

test('a poll does not start while the previous one is still running', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const get = h.api.get.bind(h.api);
    let release: () => void = () => {};
    const slow = new Promise<void>((resolve) => {
        release = resolve;
    });
    let gets = 0;
    h.api.get = async () => {
        gets += 1;
        await slow;
        return get();
    };
    const first = h.flow.pollOnce();
    await new Promise((resolve) => setTimeout(resolve, 10));
    await h.flow.pollOnce();
    await h.flow.pollOnce();
    release();
    await first;
    assert.equal(gets, 1);
});

test('notify: the objector consenting later resumes capture', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, true);
    assert.equal(h.capture.releases, 1);
    assert.ok(h.chat.includes('Live Meeting Assistant started.'));
    assert.equal(h.details[h.details.length - 1], '(cleared)');
    assert.deepEqual(h.api.notes, [
        'Meeting chat after the notice was posted',
        'Participant list after the notice was posted',
        'Meeting chat when Bo Chen objected',
        'Participant list when Bo Chen objected',
        // Who was present when consent was granted, then the typed consent's own chat screenshot.
        'Participant list when consent was granted',
        'Meeting chat when Bo Chen consented',
    ]);
});

test('where spoken replies are read, the objection acknowledgement gives the typed and the spoken consent', async () => {
    // The deployment's first consent phrase is the one offered.
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    const get = api.get.bind(api);
    api.get = async () => ({ ...(await get()), settings: { ConsentPhrases: ['I agree', 'I consent'], ObjectionPhrases: ['I object'] } });
    const h = await harness({ deployment: { mode: 'notify' }, api });
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.ok(
        h.chat.includes(
            'Bo Chen objected. Live Meeting Assistant has stopped recording and transcribing this meeting. ' +
                'If Bo Chen types or says "LMA, I agree", it can continue.',
        ),
        h.chat.join('\n'),
    );
});

test('where spoken replies are not read, the objection acknowledgement gives the chat reply only', async () => {
    const h = await harness({ deployment: { mode: 'notify', readSpokenReplies: false } });
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.ok(
        h.chat.includes(
            'Bo Chen objected. Live Meeting Assistant has stopped recording and transcribing this meeting. ' +
                'If Bo Chen types "LMA, I consent" in this chat, it can continue.',
        ),
        h.chat.join('\n'),
    );
});

test('where the platform shows no chat sender, the notice and LMA help give the spoken reply only', async () => {
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'each_participant' }, sendersHidden: true });
    assert.ok(h.chat.includes('Say "LMA, I consent" or "LMA, I object".'), h.chat.join('\n'));
    assert.ok(!h.chat.some((m) => m.startsWith('Type or say')));
    assert.equal(
        consentHelpLine(),
        'Meeting consent: say "LMA, I consent" to agree to recording and transcription, or "LMA, I object" to object.',
    );
    h.flow.stop();
});

test('where the platform shows no chat sender, the objection acknowledgement gives the spoken consent only', async () => {
    const h = await harness({ deployment: { mode: 'notify' }, sendersHidden: true });
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I object'), 'objection');
    await h.settle();
    assert.ok(
        h.chat.some((m) => m.startsWith('Bo Chen objected.') && m.endsWith('If Bo Chen says "LMA, I consent", it can continue.')),
        h.chat.join('\n'),
    );
});

test('notify with leaveOnObjection: the VP says goodbye and leaves after an objection', async () => {
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true } });
    await h.flow.handleChat('Bo Chen', 'stop recording');
    await h.settle();
    assert.deepEqual(h.left, ['Bo Chen']);
    assert.ok(h.chat.some((m) => m.includes('It will now leave the meeting.')));
    assert.ok(h.chat.includes('Live Meeting Assistant has left the room.'));
});

test('an objection entered on the meeting page stops capture and is acknowledged', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    h.api.objectFromPage('Cy Diaz');
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(h.chat.some((m) => m.startsWith('An objection for Cy Diaz was recorded in LMA.')));
});

test('evidence of an objection typed in the chat is checked', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const verified = h.api.verified.length;
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.deepEqual(h.api.notes.slice(-2), ['Meeting chat when Bo Chen objected', 'Participant list when Bo Chen objected']);
    assert.equal(h.api.verified.length, verified + 1, 'the chat screenshot');
});

test('evidence of an objection recorded in LMA is kept but not checked automatically', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const uploads = h.uploads.length;
    const verified = h.api.verified.length;
    h.api.objectFromPage('Cy Diaz');
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.uploads.length, uploads + 2);
    assert.deepEqual(h.api.notes.slice(-2), [
        'Meeting chat after an objection for Cy Diaz was recorded in LMA',
        'Participant list after an objection for Cy Diaz was recorded in LMA',
    ]);
    assert.equal(h.api.verified.length, verified, 'the chat cannot show an objection made outside it');
});

for (const [what, keep] of [
    ['off', false],
    ['not answered by the API', undefined],
] as const) {
    test(`with Keep evidence screenshots ${what}, only screenshots that are checked are stored`, async () => {
        const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
        api.keepEvidence = keep;
        const h = await harness({ deployment: { mode: 'notify' }, api });
        // The notice: the chat screenshot is checked, the participant list would not be.
        assert.deepEqual(h.api.notes, ['Meeting chat after the notice was posted']);
        assert.equal(h.uploads.length, 1);
        assert.equal(h.api.verified.length, 1);

        await h.flow.handleChat('Bo Chen', 'I object');
        await h.settle();
        assert.deepEqual(h.api.notes.slice(1), ['Meeting chat when Bo Chen objected']);
        assert.equal(h.api.verified.length, 2, 'every stored image is checked, so none outlives its check');

        h.api.objectFromPage('Cy Diaz');
        await h.flow.pollOnce();
        await h.settle();
        h.advance(60_000);
        assert.equal(h.flow.handleSpeech('Dee Eng', 'LMA, I object'), 'objection');
        await new Promise((resolve) => setTimeout(resolve, 10));
        await h.settle();
        assert.equal(h.uploads.length, 2, 'nothing for objections made outside the chat, which are not checked');
        assert.equal(h.api.notes.length, 2);
        assert.equal(h.api.verified.length, 2);
    });
}

test('evidence of an objection said aloud is kept but not checked automatically', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const uploads = h.uploads.length;
    const verified = h.api.verified.length;
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I object'), 'objection');
    // handleSpeech does not wait for the reply's handling, which queues the
    // screenshots only once the objection is recorded.
    await new Promise((resolve) => setTimeout(resolve, 10));
    await h.settle();
    assert.equal(h.uploads.length, uploads + 2);
    assert.equal(h.api.verified.length, verified);
    // Stored against the spoken objection, with no reply to scroll to.
    const objection = h.api.record?.Events?.find((e) => e.Decision === 'objection');
    assert.ok(objection?.EventId);
    assert.deepEqual(
        h.api.evidenceInputs.slice(-2).map((input) => input.EventId),
        [objection.EventId, objection.EventId],
    );
    assert.deepEqual(h.api.focuses[h.api.focuses.length - 1], {});
});

test('evidence of a typed objection is stored against it, with the VP names, and the reply scrolled to', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'LMA, I object');
    await h.settle();
    const objection = h.api.record?.Events?.find((e) => e.Decision === 'objection');
    assert.ok(objection?.EventId);
    const inputs = h.api.evidenceInputs.slice(-2);
    assert.deepEqual(
        inputs.map((input) => input.EventId),
        [objection.EventId, objection.EventId],
    );
    // The harness's own identities, the same name once.
    assert.deepEqual(inputs[0].OwnNames, ['LMA (Ana Silva)', 'LMA']);
    assert.deepEqual(h.api.focuses[h.api.focuses.length - 1], { replyText: 'LMA, I object', replySender: 'Bo Chen', replyMessageId: null });
    // The notice's evidence was for no single event.
    assert.equal(h.api.evidenceInputs[0].EventId, undefined);
});

test('evidence when a spoken consent grants the meeting is stored against it and not checked', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2); // the VP and Bo
    const verified = h.api.verified.length;
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I consent.'), 'consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    const consent = h.api.record?.Events?.find((e) => e.Decision === 'consent');
    assert.equal(consent?.Source, 'voice');
    assert.deepEqual(h.api.notes.slice(-2), ['Meeting chat when Bo Chen consented', 'Participant list when Bo Chen consented']);
    assert.equal(h.api.evidenceInputs[h.api.evidenceInputs.length - 1].EventId, consent?.EventId);
    assert.equal(h.api.verified.length, verified, 'a spoken consent is evidenced by its event, not a chat screenshot');
    h.flow.stop();
});

test('evidence when a typed consent grants the meeting is checked, with the reply scrolled to', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    const verified = h.api.verified.length;
    await h.flow.handleChat('Bo Chen', 'LMA, I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    const consent = h.api.record?.Events?.find((e) => e.Decision === 'consent');
    const reply = h.api.evidenceInputs.find((input) => input.Note === 'Meeting chat when Bo Chen consented');
    assert.equal(reply?.EventId, consent?.EventId);
    assert.deepEqual(h.api.focuses.find((focus) => focus.replyText), {
        replyText: 'LMA, I consent',
        replySender: 'Bo Chen',
        replyMessageId: null,
        only: 'chat',
    });
    assert.equal(h.api.verified.length, verified + 1, 'the reply\'s chat screenshot');
    assert.ok(h.api.notes.includes('Participant list when consent was granted'));
    h.flow.stop();
});

test('each typed consent gets its own chat screenshot, scrolled to that sender, with the message as read', async () => {
    const h = await harness({
        deployment: OPT_IN_EACH,
        revealed: { html: '<div data-message-id="m-2">Cy Diaz LMA, I consent</div>', foundBy: 'message-id' },
    });
    h.flow.noteAttendeeCount(3);
    noteParticipantSeen('Bo Chen');
    noteParticipantSeen('Cy Diaz');
    await h.flow.syncRoster();
    await h.flow.handleChat('Bo Chen', 'LMA, I consent', undefined, { id: 'm-1', platformTime: '4:17 AM' });
    await h.flow.handleChat('Cy Diaz', 'LMA, I consent', undefined, { id: 'm-2', platformTime: '4:17 AM' });
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    const replies = h.api.evidenceInputs.filter((input) => input.ChatMessage);
    assert.deepEqual(
        replies.map((input) => input.Note),
        ['Meeting chat when Bo Chen consented', 'Meeting chat when Cy Diaz consented'],
    );
    const events = h.api.record?.Events ?? [];
    assert.deepEqual(
        replies.map((input) => input.EventId),
        ['Bo Chen', 'Cy Diaz'].map((name) => events.find((e) => e.ParticipantName === name)?.EventId),
        'each image is stored against its own reply',
    );
    assert.deepEqual(
        h.api.focuses.filter((focus) => focus.replyText).map((focus) => [focus.replySender, focus.replyMessageId, focus.only]),
        [
            ['Bo Chen', 'm-1', 'chat'],
            ['Cy Diaz', 'm-2', 'chat'],
        ],
    );
    const message = replies[1].ChatMessage!;
    assert.equal(message.Sender, 'Cy Diaz');
    assert.equal(message.Text, 'LMA, I consent');
    assert.equal(message.MessageId, 'm-2');
    assert.equal(message.PlatformTime, '4:17 AM');
    assert.match(message.ReceivedAt, /^\d{4}-\d{2}-\d{2}T/);
    assert.equal(message.SnippetSource, 'page');
    assert.equal(message.Snippet, '<div data-message-id="m-2">Cy Diaz LMA, I consent</div>');
    assert.match(message.SnippetSha256 ?? '', /^[0-9a-f]{64}$/);
    assert.equal(h.api.verified.length >= 2, true, 'each reply image is checked');
    assert.ok(h.api.notes.includes('Participant list when consent was granted'));
    h.flow.stop();
});

test('message evidence keeps the page element, else the SDK message, as a hash and a bounded snippet', () => {
    const base = { sender: 'Bo Chen', text: 'I consent', receivedAt: '2026-11-02T10:00:00.000Z' };
    const long = `<div>${'x'.repeat(MAX_MESSAGE_SNIPPET_LENGTH * 2)}</div>`;
    const page = chatMessageEvidence({ ...base, meta: { id: 'm1' } }, long);
    assert.equal(page.SnippetSource, 'page');
    assert.equal(page.Snippet?.length, MAX_MESSAGE_SNIPPET_LENGTH);
    assert.equal(page.SnippetLength, long.length);
    assert.equal(page.SnippetSha256, createHash('sha256').update(long, 'utf8').digest('hex'), 'the hash is of all that was read');
    const sdk = chatMessageEvidence({ ...base, meta: sdkChatMeta(7, 1764842231000, { id: 7, text: 'I consent' }) }, null);
    assert.equal(sdk.SnippetSource, 'sdk');
    assert.equal(sdk.MessageId, '7');
    assert.equal(sdk.PlatformTime, '2025-12-04T09:57:11.000Z', 'an epoch time is kept as ISO 8601');
    assert.equal(sdk.Snippet, '{"id":7,"text":"I consent"}');
    const none = chatMessageEvidence({ ...base, meta: {} }, null);
    assert.equal(none.SnippetSource, 'none');
    assert.equal(none.Snippet, undefined);
    assert.equal(none.MessageId, undefined);
    assert.equal(none.PlatformTime, undefined, 'a platform that shows no time (Chime, Webex) gives none');
});

test('an SDK message snippet keeps only the message id, time, sender name and text', () => {
    const teams = sdkChatMeta('m-9', '2026-11-02T10:00:00.000Z', {
        senderName: 'Bo Chen',
        senderId: '8:acs:1234-abcd',
        text: 'LMA, I consent',
        id: 'm-9',
        time: '2026-11-02T10:00:00.000Z',
        links: ['https://example.com'],
    });
    assert.deepEqual(JSON.parse(teams.raw ?? '{}'), {
        id: 'm-9',
        time: '2026-11-02T10:00:00.000Z',
        senderName: 'Bo Chen',
        text: 'LMA, I consent',
    });
    assert.equal(teams.platformTime, '2026-11-02T10:00:00.000Z', 'an ISO 8601 time is kept as given');
    const zoom = sdkChatMeta(42, 1764842231, {
        senderName: 'Cy Diaz',
        senderId: '16778240',
        text: 'LMA, I consent',
        id: 42,
        time: 1764842231,
        receiverId: 0,
        receiverName: 'Everyone',
    });
    const snippet = zoom.raw ?? '';
    assert.ok(!snippet.includes('senderId') && !snippet.includes('16778240'), snippet);
    assert.ok(!snippet.includes('receiverId'), snippet);
    assert.deepEqual(Object.keys(JSON.parse(snippet)).sort(), ['id', 'senderName', 'text', 'time']);
    assert.equal(zoom.platformTime, '2025-12-04T09:57:11.000Z', 'an epoch time in seconds is kept as ISO 8601');
    assert.equal(sdkChatMeta(null, null, null).raw, null);
    assert.equal(sdkChatMeta(null, 'just now', {}).platformTime, 'just now');
});

test('only a reply typed in the chat, or no single reply, gets the chat-screenshot check', () => {
    assert.equal(checkedForEvent(null), true);
    assert.equal(checkedForEvent({ Source: 'chat' }), true);
    assert.equal(checkedForEvent({}), true, 'a reply recorded with no source was typed in the chat');
    for (const Source of ['voice', 'ui', 'pre_meeting']) assert.equal(checkedForEvent({ Source }), false, Source);
});

test('the id of a recorded event is found by who, what, how and when', () => {
    const record: ConsentRecord = {
        Events: [
            { EventId: 'e1', ParticipantName: 'Bo Chen', Decision: 'objection', Source: 'chat', OccurredAt: '2026-11-02T10:00:00.000Z' },
            { EventId: 'e2', ParticipantName: 'Bo Chen', Decision: 'objection', Source: 'voice', OccurredAt: '2026-11-02T10:00:05.000Z' },
            { EventId: 'e3', ParticipantName: 'bo  chen', Decision: 'objection', Source: 'chat', OccurredAt: '2026-11-02T10:00:09.000Z' },
        ],
    };
    const typed: RecordEventInput = { ParticipantName: 'Bo Chen', Decision: 'objection', OccurredAt: '2026-11-02T10:00:00.000Z' };
    assert.equal(recordedEventId(record, typed), 'e1');
    assert.equal(recordedEventId(record, { ...typed, OccurredAt: '2026-11-02T10:00:00Z' }), 'e1', 'the same instant written another way');
    assert.equal(recordedEventId(record, { ...typed, OccurredAt: undefined }), 'e3', 'the latest when no time is given');
    assert.equal(recordedEventId(record, { ...typed, Source: 'voice', OccurredAt: '2026-11-02T10:00:05.000Z' }), 'e2');
    assert.equal(recordedEventId(record, { ...typed, Decision: 'consent' }), undefined);
    assert.equal(recordedEventId(null, typed), undefined);
});

test('a consent in the chat after an objection recorded in LMA withdraws it', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    h.api.objectFromPage('Bo Chen');
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, false);
    h.advance(10_000);
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.api.calls.filter((c) => c === 'recordEvent:Bo Chen:consent').length, 2);
    assert.equal(h.capture.on, true);
});

test('an objection with no sender still stops capture; consent with no sender is not recorded', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(await h.flow.handleChat(null, 'I consent'), true);
    assert.ok(!h.api.calls.some((c) => c.startsWith('recordEvent')));
    assert.ok(!h.chat.some((m) => m.includes('could not tell who sent that reply')), 'nothing to say in notify');
    await h.flow.handleChat(null, 'I object');
    await h.settle();
    assert.equal(h.capture.on, false);
    const ack = h.chat.find((m) => m.startsWith('Unidentified participant objected.'));
    assert.ok(ack && !ack.includes('can continue'), 'no way to withdraw is offered to a sender nobody can name');
    assert.ok(h.api.calls.includes(`recordEvent:${'Unidentified participant'}:objection`));
});

test('a reply repeated by a chat observer is acted on once', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.equal(h.api.calls.filter((c) => c === 'recordEvent:Bo Chen:objection').length, 1);
});

test('the VP never reads its own messages as replies', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    for (const message of h.chat) assert.equal(await h.flow.handleChat(null, message), false, message);
    assert.equal(await h.flow.handleChat('LMA (Ana Silva)', 'I object'), false);
    assert.equal(h.capture.on, true);
});

test("another LMA's reply line and help line, which quote the replies, are not replies", async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    for (const message of [
        'Type or say "LMA, I consent" or "LMA, I object".',
        'Say "LMA, I consent" or "LMA, I object".',
        'Meeting consent: type or say "LMA, I consent" to agree to recording and transcription, or "LMA, I object" to object.',
    ]) {
        assert.equal(await h.flow.handleChat('LMA (Bo Chen)', message), false, message);
        assert.equal(await h.flow.handleChat('Cy Diaz', message), false, message);
    }
    assert.deepEqual(h.api.events, []);
    h.flow.stop();
});

test('a chat message ending in LMA and a consent phrase is recorded as consent', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2); // the VP and Bo
    assert.equal(await h.flow.handleChat('Bo Chen', "OK, so that's the plan. LMA, I consent."), true);
    await h.flow.syncRoster();
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.deepEqual([event.ParticipantName, event.Decision, event.Source], ['Bo Chen', 'consent', 'chat']);
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

// ─── Opt-in, each participant ───────────────────────────────────────────────

const OPT_IN_EACH = { mode: 'opt_in', consentRule: 'each_participant' };

test('opt-in: capture is withheld before joining and the meeting record is created for its consent', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    assert.equal(h.flow.held, true);
    assert.equal(h.capture.on, false);
    assert.deepEqual(h.log.slice(0, 4), ['hold', 'markJoined', 'listen:on', 'createMeeting']);
    assert.equal(h.details[0], 'Waiting for consent…');
    assert.ok(h.chat.some((m) => m.includes('Nothing is recorded or transcribed until everyone has agreed.')));
    assert.deepEqual(h.uploads, [], 'nothing is granted yet');
});

test('each participant: capture starts only when everyone present has consented', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3); // the VP and two others
    noteParticipantSeen('Bo Chen');
    await h.flow.syncRoster();
    assert.deepEqual(h.api.record?.Participants, ['Bo Chen', `${UNIDENTIFIED_PARTICIPANT} 1`]);

    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, false, 'one of two has consented');
    assert.ok(h.chat.some((m) => m === 'Thank you, Bo Chen. Still waiting for 1 unidentified participant.'));
    assert.match(h.details[h.details.length - 1], /^Waiting for consent: 1 of 2 participants present have not consented yet\.$/);

    await h.flow.handleChat('Cy Diaz', 'LMA consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    assert.equal(h.capture.releases, 1);
    assert.deepEqual(h.capture.video, ['start'], 'the screen recording starts with consent');
    assert.ok(h.chat.includes('Everyone present has consented.'));
    assert.ok(h.chat.includes('Live Meeting Assistant started.'));
    assert.equal(h.uploads.length, 3, 'a chat screenshot for each typed consent, and the participant list when consent was granted');
    assert.equal(h.details[h.details.length - 1], '(cleared)');
});

test('each participant: somebody joining while recording pauses it and the notice is posted again', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    const notices = h.api.calls.filter((c) => c === 'recordNotice').length;

    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, 'paused until the newcomer consents');
    assert.deepEqual(h.capture.video, ['start', 'stop']);
    // The repost waits a few seconds after the join; give it the chance.
    await new Promise((resolve) => setTimeout(resolve, 3100));
    await h.settle();
    assert.equal(h.api.calls.filter((c) => c === 'recordNotice').length, notices + 1);
    assert.ok(h.chat.includes('Recording and transcription are paused until everyone present has consented.'));

    await h.flow.handleChat('Dee Evans', 'I consent');
    noteParticipantSeen('Bo Chen'); // seen again since the join
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

test('"LMA start" is refused while consent is withheld', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    assert.equal(await h.flow.handleChat('Bo Chen', 'LMA start'), true);
    assert.ok(h.chat.includes('Live Meeting Assistant cannot start until consent is given.'));
    assert.equal(h.capture.on, false);
});

test('a participant who paused from the chat is not resumed by consent', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    assert.equal(await h.flow.handleChat('Bo Chen', 'LMA pause'), false, 'the handler still answers the command');
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.releases, 0);
    assert.ok(h.chat.some((m) => m.startsWith('Transcription stays paused')));
});

test('with no attendee count and no roster, each-participant consent is never granted from the chat', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.doesNotMatch(h.details[h.details.length - 1], /does not show LMA/, 'not said before a count could arrive');
    h.advance(61_000);
    await h.flow.pollOnce();
    await h.flow.handleChat('Cy Diaz', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.match(h.details[h.details.length - 1], /does not show LMA how many people are present/);
});

test('an objection that could not be recorded keeps capture withheld until it is', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const recordEvent = h.api.recordEvent.bind(h.api);
    let failures = 2;
    h.api.recordEvent = async (input) => {
        if (failures > 0) {
            failures -= 1;
            throw new Error('throttled');
        }
        return recordEvent(input);
    };
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.equal(h.capture.on, false);
    // The record does not show the objection yet and says capture is allowed:
    // it is not released on that answer.
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.equal(h.capture.releases, 0);
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.api.record?.Status, 'objected');
    assert.equal(h.capture.on, false);
});

test('where the platform shows no chat sender, a typed consent is not recorded and consent aloud is asked for', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, sendersHidden: true });
    h.flow.noteAttendeeCount(3);
    await h.flow.handleChat(null, 'I consent');
    assert.ok(
        h.chat.some((m) => m.includes('could not tell who sent that reply') && m.includes('Say "LMA, I consent" aloud instead.')),
        'said where consent is awaited, with the way that works here',
    );
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(!h.api.calls.some((c) => c.startsWith('recordEvent')), 'nothing recorded');
    assert.match(h.details[h.details.length - 1], /have not consented yet\. On this meeting platform consent is given aloud/);
});

test("a platform's own participant list is used where it accounts for everybody", async () => {
    let names = ['Bo Chen'];
    const h = await harness({ deployment: OPT_IN_EACH, readRoster: async () => names });
    h.flow.noteAttendeeCount(2);
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    names = ['Bo Chen', 'Cy Diaz'];
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    assert.deepEqual(h.api.record?.Participants, ['Bo Chen', 'Cy Diaz']);
    assert.equal(h.capture.on, false);
    h.flow.stop();
});

// ─── The notice posted again when somebody joins ────────────────────────────

const GENERIC_LEAD_IN = 'New participant(s) detected - resending the consent notice.';

test('the notice posted again names the newcomers, and says only that somebody joined where no name is known', () => {
    assert.equal(repostLeadIn([]), GENERIC_LEAD_IN);
    assert.equal(repostLeadIn(['  ', '']), GENERIC_LEAD_IN);
    assert.equal(repostLeadIn(['Dee Evans']), 'Dee Evans joined - resending the consent notice.');
    assert.equal(repostLeadIn(['Dee Evans', 'Cy Diaz']), 'Dee Evans and Cy Diaz joined - resending the consent notice.');
    assert.equal(
        repostLeadIn(['Dee Evans', 'Cy Diaz', 'Bo Chen']),
        'Dee Evans, Cy Diaz and Bo Chen joined - resending the consent notice.',
    );
    assert.equal(
        repostLeadIn(['A One', 'B Two', 'C Three', 'D Four']),
        'A One, B Two, C Three and 1 other joined - resending the consent notice.',
    );
    assert.equal(
        repostLeadIn(['A One', 'B Two', 'C Three', 'D Four', 'E Five']),
        'A One, B Two, C Three and 2 others joined - resending the consent notice.',
    );
    assert.equal(repostLeadIn(['  Dee \n  Evans ']), 'Dee Evans joined - resending the consent notice.');
    assert.equal(repostLeadIn(['x'.repeat(200)]), `${'x'.repeat(60)} joined - resending the consent notice.`);
});

/** Lets a repost scheduled with no minimum wait run. */
const repostDue = () => new Promise((resolve) => setTimeout(resolve, 20));

/** The first chat message of each notice posted, in order. */
function noticeStarts(chat: string[]): string[] {
    return chat.filter((message) => message.includes('is using Live Meeting Assistant') || message.includes('resending the consent notice'));
}

test('the first notice has no lead-in; one posted again after a join says that somebody new was detected', async () => {
    const h = await harness({ noticeRepostMinMs: 0 });
    const first = noticeStarts(h.chat);
    assert.equal(first.length, 1);
    assert.ok(!first[0].includes('resending'), 'the first notice is unchanged');
    h.flow.noteAttendeeCount(2);
    h.flow.noteAttendeeCount(3);
    await repostDue();
    await h.settle();
    const starts = noticeStarts(h.chat);
    assert.equal(starts.length, 2, 'posted once more');
    assert.ok(starts[1].startsWith(`${GENERIC_LEAD_IN} `), starts[1]);
    assert.ok(starts[1].includes('is using Live Meeting Assistant'), 'the lead-in starts the notice message, not one of its own');
    assert.ok(
        h.api.noticeTexts[h.api.noticeTexts.length - 1].startsWith(GENERIC_LEAD_IN),
        'the notice is recorded as it was posted, with its lead-in',
    );
    h.flow.stop();
});

test("a notice posted again names who came onto the platform's participant list", async () => {
    let names = ['Bo Chen'];
    const h = await harness({ readRoster: async () => names, noticeRepostMinMs: 0 });
    h.flow.noteAttendeeCount(2);
    await h.flow.syncRoster();
    await h.settle();
    names = ['Bo Chen', 'Cy Diaz', 'Dee Evans'];
    h.flow.noteAttendeeCount(4);
    await h.flow.syncRoster();
    await repostDue();
    await h.settle();
    const starts = noticeStarts(h.chat);
    assert.ok(
        starts[starts.length - 1].startsWith('Cy Diaz and Dee Evans joined - resending the consent notice. '),
        starts[starts.length - 1],
    );
    // Named once: the next repost names only whoever joins after this one.
    names = ['Bo Chen', 'Cy Diaz', 'Dee Evans', 'Eli Fox'];
    h.flow.noteAttendeeCount(5);
    await h.flow.syncRoster();
    await repostDue();
    await h.settle();
    const later = noticeStarts(h.chat);
    assert.ok(later[later.length - 1].startsWith('Eli Fox joined - resending the consent notice. '), later[later.length - 1]);
    h.flow.stop();
});

test('newcomers whose repost gave way to a notice still being posted are not named again by the next one', async () => {
    let names = ['Bo Chen'];
    const h = await harness({ readRoster: async () => names, noticeRepostMinMs: 0 });
    h.flow.noteAttendeeCount(2);
    await h.flow.syncRoster();
    await h.settle();
    const flow = h.flow as unknown as { noticeInFlight: boolean };
    names = ['Bo Chen', 'Cy Diaz'];
    const posted = h.chat.length;
    flow.noticeInFlight = true; // another notice is still being posted when the repost comes due; Cy Diaz sees it
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await repostDue();
    flow.noticeInFlight = false;
    assert.equal(h.chat.length, posted, 'the repost gave way to the notice being posted');
    names = ['Bo Chen', 'Cy Diaz', 'Dee Evans'];
    h.flow.noteAttendeeCount(4);
    await h.flow.syncRoster();
    await repostDue();
    await h.settle();
    const starts = noticeStarts(h.chat);
    assert.ok(starts[starts.length - 1].startsWith('Dee Evans joined - resending the consent notice. '), starts[starts.length - 1]);
    h.flow.stop();
});

test('the first notice to reach the chat has no lead-in, even when it is posted because somebody joined', async () => {
    let failing = true;
    const h = await harness({ noticeRepostMinMs: 0, sendFails: () => failing });
    assert.equal(noticeStarts(h.chat).length, 0, 'the first notice could not be posted');
    failing = false;
    h.flow.noteAttendeeCount(2);
    h.flow.noteAttendeeCount(3);
    await repostDue();
    await h.settle();
    const starts = noticeStarts(h.chat);
    assert.ok(starts.length >= 1, 'a notice reached the chat');
    assert.ok(!starts[0].includes('resending'), starts[0]);
    h.flow.stop();
});

test('a lead-in that is posted with the notice is not read back as a reply', async () => {
    const h = await harness({ noticeRepostMinMs: 0 });
    h.flow.noteAttendeeCount(2);
    h.flow.noteAttendeeCount(3);
    await repostDue();
    await h.settle();
    const reposted = noticeStarts(h.chat).pop() as string;
    assert.equal(h.flow.isOwnMessage(reposted), true);
    h.flow.stop();
});

// ─── Opt-in, owner attests ──────────────────────────────────────────────────

test('owner attests: capture waits for the attestation made on the meeting page', async () => {
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' } });
    assert.ok(h.chat.includes('Recording starts when Ana Silva confirms in LMA that everyone has agreed.'));
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, false, 'a participant reply is recorded but is not the attestation');
    h.api.attest();
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, true);
    assert.ok(h.chat.includes('Ana Silva confirmed in LMA that everyone has agreed.'));
    assert.equal(h.uploads.length, 3, "Bo Chen's reply, then the chat and the participant list at the attestation");
});

test('owner attests: an objection still stops capture after the attestation', async () => {
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' } });
    h.api.attest();
    await h.flow.pollOnce();
    await h.settle();
    await h.flow.handleChat('Bo Chen', 'I do not consent');
    await h.settle();
    assert.equal(h.capture.on, false);
});

// ─── The meeting's own choice, start retries, evidence budget ───────────────

test("the meeting's own choice is asked for, and the deployment's used when it is refused", async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.refuseChoice = true;
    const h = await harness({ deployment: { mode: 'notify' }, choice: { mode: 'opt_in', rule: 'owner_attests' }, api });
    assert.deepEqual(h.api.starts[0].Mode, 'opt_in');
    assert.equal(h.api.starts[1].Mode, undefined);
    assert.equal(h.api.record?.Mode, 'notify');
    // The VP held capture for opt-in; the meeting turned out notify, so it runs.
    assert.equal(h.capture.on, true);
});

test("a temporary refusal keeps the meeting's own choice", async () => {
    const api = new FakeApi({ mode: 'off', rule: 'each_participant' });
    const start = api.start.bind(api);
    let busy = 1;
    api.start = async (input) => {
        if (busy > 0) {
            busy -= 1;
            api.starts.push(input);
            throw new ConsentApiError("the meeting's consent kept changing; try again", 'Lambda:Unhandled');
        }
        return start(input);
    };
    const h = await harness({ deployment: { mode: 'off' }, choice: { mode: 'opt_in', rule: 'owner_attests' }, api });
    assert.equal(h.api.starts.length, 2);
    assert.equal(h.api.starts[1].Mode, 'opt_in', 'asked for again, not dropped');
    assert.equal(h.api.record?.Mode, 'opt_in');
    assert.equal(h.capture.on, false);
});

test('in notify, the notice is posted after the first failed start, not after the last', async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.notCreatedFor = 1000;
    const chat: string[] = [];
    const noticeAtSleep: boolean[] = [];
    const h = await harness({
        deployment: { mode: 'notify' },
        api,
        chat,
        onSleep: () => noticeAtSleep.push(chat.some((m) => m.includes('If you do not agree'))),
    });
    assert.equal(noticeAtSleep[0], true, 'already posted when the first retry waits');
    assert.equal(h.chat.filter((m) => m.includes('If you do not agree')).length, 1, 'posted once');
});

test('a meeting that chose Off in an opt-in deployment captures as usual and says so on its record', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, choice: { mode: 'off' } });
    assert.equal(h.capture.holds, 0);
    assert.equal(h.capture.on, true);
    assert.deepEqual(h.api.starts.map((s) => s.Mode), ['off']);
    assert.equal(h.api.record?.Mode, 'off');
    assert.deepEqual(h.chat, [], 'no notice');
    assert.equal(h.flow.active, false);
    assert.equal(await h.flow.handleChat('Bo Chen', 'I object'), false);
});

test('a meeting that chose Off, read only after joining, still goes on its record, and capture is released', async () => {
    const events: string[] = [];
    const api = new FakeApi({ mode: 'opt_in', rule: 'each_participant' });
    let readable = false;
    let on = true;
    const flow = new MeetingConsentFlow({
        capture: {
            isOn: () => on,
            hold: () => {
                on = false;
                events.push('hold');
            },
            release: () => {
                on = true;
                events.push('release');
            },
            startVideo: async () => {},
            stopVideo: async () => {},
        },
        api: () => api,
        setStatusDetail: async () => {},
        createMeeting: async () => {},
        upload: async () => {},
        callId: () => 'c',
        lmaUser: 'Ana',
        meetingName: 'm',
        ownIdentities: [],
        startMessages: () => ['started'],
        exitMessages: () => [],
        sleep: async () => {},
        startAttempts: 1,
    });
    await flow.prepare(
        async () => {
            if (!readable) throw new Error('AppSync unavailable');
            return { mode: 'off' };
        },
        async () => ({ mode: 'opt_in', consentRule: 'each_participant' }),
    );
    flow.attach({ sendMessages: async () => true, leave: () => {} });
    await flow.begun;
    assert.deepEqual(events, ['hold']);
    readable = true;
    await flow.pollOnce();
    assert.deepEqual(api.starts.map((s) => s.Mode), ['off']);
    assert.equal(api.record?.Mode, 'off');
    assert.deepEqual(events, ['hold', 'release']);
    assert.equal(flow.active, false);
});

test('a participant shown as "Unknown" can still object', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(await h.flow.handleChat('Unknown', 'I object'), true);
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(h.api.calls.includes('recordEvent:Unidentified participant:objection'));
});

test('a meeting that chose Off, refused by the resolver, runs the deployment mode', async () => {
    const api = new FakeApi({ mode: 'opt_in', rule: 'each_participant' });
    api.refuseChoice = true;
    const h = await harness({ deployment: OPT_IN_EACH, choice: { mode: 'off' }, api });
    assert.deepEqual(h.api.starts.map((s) => s.Mode), ['off', undefined]);
    assert.equal(h.api.record?.Mode, 'opt_in');
    assert.equal(h.capture.on, false, 'withheld, as the deployment requires');
    assert.ok(h.chat.some((m) => m.includes('Nothing is recorded or transcribed until everyone has agreed.')));
});

test('consent is started once the meeting record exists', async () => {
    const api = new FakeApi({ mode: 'opt_in', rule: 'each_participant' });
    api.notCreatedFor = 3;
    const h = await harness({ deployment: OPT_IN_EACH, api });
    assert.equal(h.api.starts.length, 4);
    assert.ok(h.api.calls.includes('recordNotice'));
});

test('replies before consent has started are recorded once it has', async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.notCreatedFor = 1000;
    const h = await harness({ deployment: { mode: 'notify' }, api });
    assert.ok(h.chat.some((m) => m.includes('If you do not agree')), 'the notice is posted even before the record can be written');
    await h.flow.handleChat('Bo Chen', 'I object');
    assert.equal(h.capture.on, false, 'and an objection stops capture at once');
    api.notCreatedFor = 0;
    await h.flow.pollOnce();
    await h.settle();
    assert.ok(api.calls.includes('recordEvent:Bo Chen:objection'));
    assert.equal(api.record?.Status, 'objected');
});

test('a notice posted before consent could start is recorded as it was posted', async () => {
    const api = new FakeApi({ mode: 'opt_in', rule: 'owner_attests' });
    api.notCreatedFor = 1000;
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' }, api });
    const posted = h.chat.filter((m) => !m.startsWith('Live Meeting Assistant started')).join(' ');
    assert.ok(posted.includes('confirms in LMA'), 'the owner-attests line was posted');
    api.notCreatedFor = 0;
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(api.noticeTexts.length, 1);
    assert.equal(api.noticeTexts[0], posted);
});

// ─── A notice the chat would not take ───────────────────────────────────────

test('notify: a notice the chat did not take is not recorded, and is posted and recorded on a later poll', async () => {
    let failing = true;
    const h = await harness({ deployment: { mode: 'notify' }, sendFails: () => failing });
    assert.ok(!h.chat.some((m) => m.includes('If you do not agree, say so')), 'nothing reached the chat');
    assert.ok(!h.api.calls.includes('recordNotice'), 'not recorded as posted');
    assert.notEqual(h.api.record?.Status, 'granted', 'notify is granted only once the notice is recorded');

    // Not tried again before its wait is over.
    failing = false;
    h.advance(10_000);
    await h.flow.pollOnce();
    await h.settle();
    assert.ok(!h.api.calls.includes('recordNotice'));

    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.chat.filter((m) => m.includes('If you do not agree, say so')).length, 1, 'posted once');
    assert.ok(h.chat.some((m) => m.includes('"LMA, I object"')), 'with the reply line');
    assert.equal(h.api.calls.filter((c) => c === 'recordNotice').length, 1);
    assert.equal(h.api.noticeTexts[0], h.chat.join(' '), 'recorded as it was posted');
    assert.equal(h.api.record?.Status, 'granted');
    h.flow.stop();
});

test('a send that throws counts as not posted', async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    const deployment = effectiveConsentSettings({ mode: 'notify' });
    let now = Date.parse('2026-11-02T10:00:00.000Z');
    const flow = new MeetingConsentFlow({
        clock: () => now,
        capture: { isOn: () => true, hold: () => {}, release: () => {}, startVideo: async () => {}, stopVideo: async () => {} },
        api: () => api,
        setStatusDetail: async () => {},
        createMeeting: async () => {},
        upload: async () => {},
        callId: () => 'm-1',
        lmaUser: 'Ana Silva',
        meetingName: 'Weekly sync',
        ownIdentities: ['LMA'],
        startMessages: () => [],
        exitMessages: () => [],
        sleep: async () => {},
        startRetryMs: 0,
    });
    await flow.prepare(async () => null, async () => ({ mode: deployment.mode }));
    let throws = true;
    const chat: string[] = [];
    flow.attach({
        sendMessages: async (messages) => {
            if (throws) throw new Error('page gone');
            chat.push(...messages);
            return true;
        },
        leave: () => {},
    });
    await flow.begun;
    await flow.evidenceSettled();
    assert.ok(!api.calls.includes('recordNotice'));
    throws = false;
    now += NOTICE_RETRY_MS;
    await flow.pollOnce();
    await flow.evidenceSettled();
    assert.equal(api.calls.filter((c) => c === 'recordNotice').length, 1);
    assert.ok(chat.length > 0);
    flow.stop();
});

test('a notice that is never taken is tried a bounded number of times', async () => {
    let attempts = 0;
    const h = await harness({
        deployment: { mode: 'notify' },
        screenshots: false,
        sendFails: (messages) => {
            if (messages.some((m) => m.startsWith('Type or say "LMA, I consent"'))) attempts += 1;
            return true;
        },
    });
    for (let i = 0; i < MAX_NOTICE_ATTEMPTS + 5; i += 1) {
        h.advance(NOTICE_RETRY_MS);
        await h.flow.pollOnce();
    }
    await h.settle();
    assert.equal(attempts, MAX_NOTICE_ATTEMPTS);
    assert.ok(!h.api.calls.includes('recordNotice'));
    h.flow.stop();
});

test('opt-in: the notice is retried until posted, and only then recorded', async () => {
    let failing = true;
    const h = await harness({ deployment: OPT_IN_EACH, sendFails: () => failing });
    assert.equal(h.capture.on, false);
    assert.ok(!h.api.calls.includes('recordNotice'));
    failing = false;
    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.api.calls.filter((c) => c === 'recordNotice').length, 1);
    assert.ok(h.chat.some((m) => m.includes('"LMA, I consent"')), 'the reply line was posted with it');
    h.flow.stop();
});

test('each participant: a notice re-posted for a newcomer that the chat did not take is retried, then recorded', async () => {
    let failing = false;
    const h = await harness({ deployment: OPT_IN_EACH, sendFails: () => failing });
    h.flow.noteAttendeeCount(2);
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    const notices = h.api.calls.filter((c) => c === 'recordNotice').length;

    failing = true;
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    // The repost waits a few seconds after the join; give it the chance.
    await new Promise((resolve) => setTimeout(resolve, 3100));
    await h.settle();
    assert.equal(h.api.calls.filter((c) => c === 'recordNotice').length, notices, 'the repost was not taken, so not recorded');

    failing = false;
    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.api.calls.filter((c) => c === 'recordNotice').length, notices + 1);
    assert.ok(h.chat.includes('Recording and transcription are paused until everyone present has consented.'));
    h.flow.stop();
});

test('evidence stops at the per-meeting budget', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    for (let i = 0; i < 20; i += 1) {
        await h.flow.handleChat(`P${i}`, 'I object');
        await h.flow.handleChat(`P${i}`, 'I consent');
    }
    await h.settle();
    assert.equal(h.uploads.length, MAX_EVIDENCE_IMAGES);
});

test('many typed consents leave images for the grant\'s participant list and for an objection', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    const names = Array.from({ length: 22 }, (_, i) => `Person ${i + 1}`);
    h.flow.noteAttendeeCount(names.length + 1);
    for (const name of names) noteParticipantSeen(name);
    await h.flow.syncRoster();
    for (const [i, name] of names.entries()) {
        await h.flow.handleChat(name, 'LMA, I consent', undefined, { id: `m-${i}` });
    }
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true, 'every typed consent counts, with or without a screenshot');
    const replyImages = h.api.evidenceInputs.filter((input) => input.ChatMessage).map((input) => input.Note);
    assert.equal(replyImages.length, MAX_CONSENT_REPLY_EVIDENCE_IMAGES);
    assert.deepEqual(replyImages.slice(-1), [`Meeting chat when Person ${MAX_CONSENT_REPLY_EVIDENCE_IMAGES} consented`]);
    // The reply that granted the meeting has no image of its own, so the
    // grant's screenshots are of the chat at that reply and of who was present.
    const last = names[names.length - 1];
    assert.ok(h.api.notes.includes(`Meeting chat when ${last} consented`), h.api.notes.join('\n'));
    assert.ok(h.api.notes.includes(`Participant list when ${last} consented`), h.api.notes.join('\n'));
    await h.flow.handleChat('Person 1', 'LMA, I object');
    await h.settle();
    assert.ok(h.api.notes.includes('Meeting chat when Person 1 objected'), h.api.notes.join('\n'));
    assert.ok(h.uploads.length <= MAX_EVIDENCE_IMAGES);
});

// ─── A chat that may be turned off soon after admission ─────────────────────

test('the notice is posted before the meeting record and its consent are started, and recorded once they are', async () => {
    let chatAtCreate = -1;
    const chat: string[] = [];
    const h = await harness({ deployment: OPT_IN_EACH, chat, onCreateMeeting: () => (chatAtCreate = chat.length) });
    assert.ok(chatAtCreate > 0, 'the notice was in the chat when the START event was sent');
    assert.ok(h.chat[0].includes('Nothing is recorded or transcribed until everyone has agreed.'), h.chat.join('\n'));
    assert.equal(h.api.calls.filter((c) => c === 'recordNotice').length, 1, 'recorded once consent started');
    assert.equal(h.chat.filter((m) => m.includes('Nothing is recorded or transcribed')).length, 1, 'posted once');
    assert.ok(h.api.noticeTexts[0].startsWith(h.chat[0]), 'what was posted is what is recorded');
    h.flow.stop();
});

test("a notice posted for the meeting's own choice is posted again in the mode the record says, when the choice is refused", async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.refuseChoice = true;
    const h = await harness({ deployment: { mode: 'notify' }, choice: { mode: 'opt_in', rule: 'owner_attests' }, api });
    assert.ok(h.chat.some((m) => m.includes('Nothing is recorded or transcribed until everyone has agreed.')), 'the first notice was for opt-in');
    assert.equal(h.api.record?.Mode, 'notify');
    assert.ok(h.chat.some((m) => m.includes('If you do not agree, say so')), "then the record's notice");
    assert.equal(h.api.noticeTexts.length, 1);
    assert.ok(h.api.noticeTexts[0].includes('If you do not agree, say so'), 'the notice recorded is the one for the mode the meeting runs in');
    h.flow.stop();
});

test("a notice posted under the meeting's own opt-in rule is posted again under the record's rule, when the choice is refused", async () => {
    const api = new FakeApi({ mode: 'opt_in', rule: 'owner_attests' });
    api.refuseChoice = true;
    const h = await harness({
        deployment: { mode: 'opt_in', consentRule: 'owner_attests' },
        choice: { mode: 'opt_in', rule: 'each_participant' },
        api,
    });
    assert.equal(h.api.record?.Rule, 'owner_attests');
    const ownerLine = 'Recording starts when Ana Silva confirms in LMA that everyone has agreed.';
    assert.equal(h.chat.filter((m) => m === ownerLine).length, 1, 'the second notice carries the owner-attests line');
    assert.ok(h.chat.indexOf(ownerLine) > h.chat.findIndex((m) => m.includes('Nothing is recorded')), h.chat.join('\n'));
    assert.equal(h.api.noticeTexts.length, 1);
    assert.ok(h.api.noticeTexts[0].includes(ownerLine), 'the notice recorded is the one for the rule the meeting runs under');
    h.flow.stop();
});

test("a notice posted at once is posted again as the record's notice when the meeting's consent has a notice of its own", async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.customNotice = 'Ana records this sync for the minutes.';
    const h = await harness({ deployment: { mode: 'notify' }, api });
    assert.ok(h.chat.some((m) => m.includes('If you do not agree, say so')), 'the deployment notice went out at once');
    assert.ok(h.chat.includes('Ana records this sync for the minutes.'), "then the record's own notice");
    assert.equal(h.api.noticeTexts.length, 1);
    assert.ok(h.api.noticeTexts[0].startsWith('Ana records this sync for the minutes.'), "the record's notice is the one recorded");
    h.flow.stop();
});

test('a notice of the meeting\'s own that matches the deployment\'s, line breaks and all, is posted once', async () => {
    const notice = '{LMA_USER} records this meeting ({meeting}).\n\nObject  at any time.';
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.customNotice = 'Ana Silva records this meeting (Weekly sync).\n\nObject  at any time.';
    const h = await harness({ deployment: { mode: 'notify', notifyNoticeText: notice }, api });
    assert.equal(h.chat.filter((m) => m.includes('Ana Silva records this meeting')).length, 1, h.chat.join('\n'));
    assert.equal(h.api.noticeTexts.length, 1);
    h.flow.stop();
});

test('a notice posted at once that matches the record is posted once', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    assert.equal(h.chat.filter((m) => m.includes('Nothing is recorded or transcribed')).length, 1);
    h.flow.stop();
});

/** The API as the resolver answers a notice that names {retention}: rendered with its sentences. */
class RetentionApi extends FakeApi {
    retentionReads = 0;

    constructor(
        private readonly sentences: string | Error,
        notice: string,
    ) {
        super({ mode: 'notify', rule: 'each_participant' });
        this.customNotice = notice;
    }

    async retentionText(): Promise<string> {
        this.retentionReads += 1;
        if (this.sentences instanceof Error) throw this.sentences;
        return this.sentences;
    }
}

const RETENTION_NOTICE = '{LMA_USER} records this meeting ({meeting}). {retention} Object to stop it.';
const SENTENCES = 'The transcript is deleted 15 minutes after the summary is written.';

test("a notice naming {retention} is posted at once with the API's sentences, and once", async () => {
    const api = new RetentionApi(SENTENCES, `Ana Silva records this meeting (Weekly sync). ${SENTENCES} Object to stop it.`);
    const h = await harness({ deployment: { mode: 'notify', notifyNoticeText: RETENTION_NOTICE }, api });
    const posted = h.chat.filter((m) => m.includes('Ana Silva records this meeting'));
    assert.equal(posted.length, 1, h.chat.join('\n'));
    assert.ok(posted[0].includes(SENTENCES), posted[0]);
    assert.ok(!h.chat.some((m) => m.includes('{retention}')), 'the placeholder is never posted as written');
    assert.equal(api.retentionReads, 1);
    assert.equal(h.api.noticeTexts.length, 1);
    assert.ok(h.api.noticeTexts[0].includes(SENTENCES));
    h.flow.stop();
});

test("a notice naming {retention} whose sentences cannot be read is posted without them, then as the record's", async () => {
    const api = new RetentionApi(new Error('unreachable'), `Ana Silva records this meeting (Weekly sync). ${SENTENCES} Object to stop it.`);
    const h = await harness({ deployment: { mode: 'notify', notifyNoticeText: RETENTION_NOTICE }, api });
    assert.ok(h.chat.includes('Ana Silva records this meeting (Weekly sync). Object to stop it.'), h.chat.join('\n'));
    assert.ok(!h.chat.some((m) => m.includes('{retention}')), 'the placeholder is never posted as written');
    assert.ok(h.chat.some((m) => m.includes(SENTENCES)), "the record's notice, with the sentences, follows");
    h.flow.stop();
});

test('a notice without {retention} does not ask for the sentences', async () => {
    const api = new RetentionApi(SENTENCES, 'unused');
    api.customNotice = undefined;
    await harness({ deployment: { mode: 'notify' }, api });
    assert.equal(api.retentionReads, 0);
});

test('a chat the platform shows as turned off stops the notice retries, and the detail line says the meeting is not recorded without its notice', async () => {
    let attempts = 0;
    const h = await harness({
        deployment: OPT_IN_EACH,
        sendFails: () => {
            attempts += 1;
            return true;
        },
        chatTurnedOff: () => true,
    });
    const first = attempts;
    assert.equal(first, 1, 'tried once');
    for (let i = 0; i < 5; i += 1) {
        h.advance(NOTICE_RETRY_MS);
        await h.flow.pollOnce();
    }
    await h.settle();
    assert.equal(attempts, first, 'not tried again');
    assert.ok(!h.api.calls.includes('recordNotice'), 'a notice nobody saw is not recorded as posted');
    assert.equal(h.details[h.details.length - 1], NOTICE_CHAT_OFF_DETAIL);
    h.flow.stop();
});

test('a chat turned off after the notice was posted is reported on the detail line, and nothing more is posted', async () => {
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' } });
    assert.ok(h.chat.some((m) => m.includes('Nothing is recorded')), 'the notice was posted');
    const posted = h.chat.length;
    await h.flow.noteChatTurnedOff();
    const last = h.details[h.details.length - 1];
    assert.ok(last.startsWith('Waiting for consent') && last.endsWith(CHAT_OFF_DETAIL), last);
    h.api.attest();
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, true, 'the attestation still starts capture');
    assert.equal(h.chat.length, posted, 'nothing more is posted');
    assert.equal(h.details[h.details.length - 1], CHAT_OFF_DETAIL, 'cleared down to the chat-off line');
    h.flow.stop();
});

test('a chat that fails without being shown as turned off is still tried again', async () => {
    let attempts = 0;
    const h = await harness({
        deployment: OPT_IN_EACH,
        sendFails: () => {
            attempts += 1;
            return true;
        },
        chatTurnedOff: () => false,
    });
    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    await h.settle();
    assert.ok(attempts >= 2, `attempts=${attempts}`);
    assert.ok(!h.details.some((d) => d.includes(CHAT_OFF_DETAIL)));
    h.flow.stop();
});

test('where senders are shown (the Teams light-meetings client), the reply line is the one Zoom and Meet post', async () => {
    const spoken = await harness({ deployment: { mode: 'notify' } });
    assert.ok(spoken.chat.includes(REPLY_LINE('I consent', 'I object')), spoken.chat.join('\n'));
    spoken.flow.stop();
    const chatOnly = await harness({ deployment: { mode: 'notify', readSpokenReplies: false } });
    assert.ok(chatOnly.chat.includes(CHAT_ONLY_REPLY_LINE('I consent', 'I object', 'Ana Silva')), chatOnly.chat.join('\n'));
    chatOnly.flow.stop();
    const hidden = await harness({ deployment: { mode: 'notify' }, sendersHidden: true });
    assert.ok(hidden.chat.includes(SPOKEN_REPLY_LINE('I consent', 'I object')), 'senders hidden: aloud only');
    hidden.flow.stop();
});

test('a typed consent with the sender the chat shows is recorded under that sender; one without a sender is not', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3); // the VP, Strahan, Bob and Test browser
    assert.equal(await h.flow.handleChat('Strahan, Bob', 'LMA, I consent'), true);
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.equal(event.ParticipantName, 'Strahan, Bob');
    assert.equal(event.Decision, 'consent');
    assert.equal(event.Source, 'chat');
    const before = h.api.events.length;
    assert.equal(await h.flow.handleChat(null, 'LMA, I consent'), true);
    await h.settle();
    assert.equal(h.api.events.length, before, 'a consent with no sender is not recorded');
    assert.ok(
        h.chat.includes('Live Meeting Assistant could not tell who sent that reply, so it was not recorded as consent.'),
        h.chat.join('\n'),
    );
    assert.equal(h.capture.on, false, 'Test browser has not consented');
    h.flow.stop();
});

test("the VP's own name as a chat sender is never consent", async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    assert.equal(await h.flow.handleChat('LMA (Ana Silva)', 'LMA, I consent'), false);
    await h.settle();
    assert.ok(!h.api.events.some((e) => e.Decision === 'consent'));
    h.flow.stop();
});

test('once the participant list can no longer be read, the detail line says so while each participant is awaited', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    await h.flow.noteParticipantListLost();
    await h.flow.pollOnce();
    await h.settle();
    const last = h.details[h.details.length - 1];
    assert.ok(last.startsWith('Waiting for consent'), last);
    assert.ok(last.includes(PARTICIPANT_LIST_LOST_DETAIL), last);
    h.flow.stop();
    const notify = await harness({ deployment: { mode: 'notify' } });
    await notify.flow.noteParticipantListLost();
    assert.ok(!notify.details.some((d) => d.includes(PARTICIPANT_LIST_LOST_DETAIL)), 'only where each participant consents');
    notify.flow.stop();
});

// ─── Spoken replies ─────────────────────────────────────────────────────────

test('a spoken consent from a named speaker is recorded with source voice', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2); // the VP and Bo
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I consent.'), 'consent');
    await h.flow.syncRoster();
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.equal(event.ParticipantName, 'Bo Chen');
    assert.equal(event.Decision, 'consent');
    assert.equal(event.Source, 'voice');
    assert.equal(h.capture.on, true, 'the only participant present consented aloud');
    h.flow.stop();
});

// ─── Two signals: LMA's listening and the meeting's captions ───────────────

/** A caption line's image, as CaptionReader.shootLine answers it, counting how often it was taken. */
function captionShots(answer: 'image' | 'gone' = 'image') {
    const taken: string[] = [];
    return {
        taken,
        shoot: (label: string) => async () => {
            taken.push(label);
            return answer === 'image' ? { image: Buffer.from(`caption:${label}`), capturedAt: '2026-11-02T10:00:05.000Z' } : null;
        },
    };
}

const settleAll = async (h: Harness): Promise<void> => {
    for (let i = 0; i < 4; i += 1) await h.settle();
};

test('a consent the captions hear first is acted on at once; the listening session hearing it adds its signal, not a second reply', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    const shots = captionShots();
    h.flow.noteAttendeeCount(2);
    assert.equal(h.flow.wantsCaptionReplies, true);
    assert.equal(h.flow.handleCaptionReply('Bo Chen', 'LMA, I consent.', shots.shoot('bo')), 'consent');
    await h.flow.syncRoster();
    await settleAll(h);
    assert.equal(h.capture.on, true, 'granted on the first signal');
    h.advance(2500);
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I consent.'), 'consent');
    await settleAll(h);
    const voiced = (h.api.record?.Events ?? []).filter((e) => e.Source === 'voice');
    assert.equal(voiced.length, 1, 'one reply on the record');
    assert.deepEqual(voiced[0].Signals, ['listening', 'captions']);
    assert.deepEqual(
        h.api.events.map((e) => [e.Signals, e.ConfirmsEventId ?? null]),
        [
            [['captions'], null],
            [['listening', 'captions'], voiced[0].EventId],
        ],
    );
    assert.deepEqual(shots.taken, ['bo'], 'the line was pictured once, when the reply was acted on');
    h.flow.stop();
});

test('the caption line of a spoken reply is stored against its event and checked', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    const shots = captionShots();
    h.flow.noteAttendeeCount(2);
    h.flow.handleCaptionReply('Bo Chen', 'LMA, I consent.', shots.shoot('bo'));
    await h.flow.syncRoster();
    await settleAll(h);
    const [event] = (h.api.record?.Events ?? []).filter((e) => e.Source === 'voice');
    const caption = h.api.evidenceInputs.filter((input) => /-caption-[0-9a-f]+\.jpg$/.test(input.S3Key));
    assert.equal(caption.length, 1);
    assert.equal(caption[0].EventId, event.EventId);
    assert.equal(caption[0].Note, 'Caption line when Bo Chen consented aloud');
    assert.equal(caption[0].CapturedAt, '2026-11-02T10:00:05.000Z');
    assert.ok(h.uploads.includes(caption[0].S3Key));
    const stored = (h.api.record?.Evidence ?? []).find((entry) => entry.S3Key === caption[0].S3Key);
    assert.ok(stored?.EvidenceId && h.api.verified.includes(stored.EvidenceId), 'its check is asked for');
    h.flow.stop();
});

test('an objection the listening session hears first stops capture at once; the captions add their signal and the line', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const shots = captionShots();
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I object'), 'objection');
    assert.equal(h.capture.on, false, 'stopped by the first signal');
    await settleAll(h);
    h.advance(1500);
    assert.equal(h.flow.handleCaptionReply('Bo Chen', 'LMA, I object.', shots.shoot('bo')), 'objection');
    await settleAll(h);
    const objections = (h.api.record?.Events ?? []).filter((e) => e.Decision === 'objection');
    assert.equal(objections.length, 1);
    assert.deepEqual(objections[0].Signals, ['listening', 'captions']);
    assert.equal(h.chat.filter((m) => m.startsWith('Bo Chen objected.')).length, 1, 'acted on once');
    const caption = h.api.evidenceInputs.find((input) => /-caption-/.test(input.S3Key));
    assert.equal(caption?.EventId, objections[0].EventId);
    assert.equal(caption?.Note, 'Caption line when Bo Chen objected aloud');
    h.flow.stop();
});

test('an objection with no speaker and the same objection named by the captions are one objection', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    h.flow.handleSpeech(null, 'LMA, please stop recording now');
    await settleAll(h);
    h.flow.handleCaptionReply('Bo Chen', 'LMA, please stop recording now.', captionShots().shoot('bo'));
    await settleAll(h);
    const objections = (h.api.record?.Events ?? []).filter((e) => e.Decision === 'objection');
    assert.deepEqual(
        objections.map((e) => [e.ParticipantName, e.Signals]),
        [[UNKNOWN_SENDER, ['listening', 'captions']]],
    );
    const caption = h.api.evidenceInputs.find((input) => /-caption-/.test(input.S3Key));
    assert.equal(caption?.EventId, objections[0].EventId);
    assert.equal(caption?.Note, 'Caption line when Bo Chen objected aloud', 'named as the captions show the speaker');
    h.flow.stop();
});

test('replies of different participants apart in time, or heard again by the same signal, are not one reply heard twice', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3);
    h.flow.handleCaptionReply('Bo Chen', 'LMA, I consent.', captionShots().shoot('bo'));
    // Further apart than one reply attributed differently can be.
    h.advance(SPEAKER_DISAGREEMENT_MS);
    h.flow.handleSpeech('Cy Diaz', 'LMA, I consent.');
    h.flow.handleSpeech('Cy Diaz', 'LMA consent');
    await h.flow.syncRoster();
    await settleAll(h);
    const voiced = (h.api.record?.Events ?? []).filter((e) => e.Source === 'voice');
    assert.deepEqual(
        voiced.map((e) => [e.ParticipantName, e.Signals]),
        [
            ['Bo Chen', ['captions']],
            ['Cy Diaz', ['listening']],
        ],
    );
    assert.equal(h.api.events.filter((e) => e.ConfirmsEventId).length, 0);
    h.flow.stop();
});

test('the other signal hearing a reply after SIGNAL_MATCH_MS is a new reading, and a consent already given takes no picture', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    const shots = captionShots();
    h.flow.noteAttendeeCount(2);
    h.flow.handleSpeech('Bo Chen', 'LMA, I consent.');
    await h.flow.syncRoster();
    await settleAll(h);
    h.advance(SIGNAL_MATCH_MS);
    assert.equal(h.flow.handleCaptionReply('Bo Chen', 'LMA, I consent.', shots.shoot('bo')), 'consent');
    await settleAll(h);
    const voiced = (h.api.record?.Events ?? []).filter((e) => e.Source === 'voice');
    assert.deepEqual(voiced.map((e) => e.Signals), [['listening']]);
    assert.deepEqual(shots.taken, [], 'Bo had consented already: nothing of the line is kept');
    h.flow.stop();
});

test('caption line images of consents stay within the consents allowance, leaving room for an objection', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const shots = captionShots();
    for (let n = 1; n <= MAX_CONSENT_REPLY_EVIDENCE_IMAGES + 2; n += 1) {
        h.flow.handleCaptionReply(`Person ${n}`, 'LMA, I consent.', shots.shoot(`p${n}`));
        h.advance(SIGNAL_MATCH_MS);
    }
    await settleAll(h);
    const consentImages = h.api.evidenceInputs.filter((i) => /-caption-/.test(i.S3Key) && /consented/.test(i.Note ?? ''));
    assert.equal(consentImages.length, MAX_CONSENT_REPLY_EVIDENCE_IMAGES);
    h.flow.handleCaptionReply('Bo Chen', 'LMA, I object.', shots.shoot('bo'));
    await settleAll(h);
    assert.ok(h.api.evidenceInputs.some((i) => i.Note === 'Caption line when Bo Chen objected aloud'));
    h.flow.stop();
});

test('a caption line that has left the screen leaves the reply without an image, and nothing is stored', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const gone = captionShots('gone');
    h.flow.handleCaptionReply('Bo Chen', 'LMA, I object.', gone.shoot('bo'));
    await settleAll(h);
    assert.deepEqual(gone.taken, ['bo']);
    assert.equal(h.api.evidenceInputs.filter((input) => /-caption-/.test(input.S3Key)).length, 0);
    assert.equal(h.uploads.filter((key) => /-caption-/.test(key)).length, 0);
    h.flow.stop();
});

test('with Read spoken replies from the captions off, or spoken replies off, caption lines are not read', async () => {
    for (const deployment of [
        { ...OPT_IN_EACH, readCaptionReplies: false },
        { ...OPT_IN_EACH, readSpokenReplies: false },
    ]) {
        const h = await harness({ deployment });
        assert.equal(h.flow.usesCaptions, false);
        assert.equal(h.flow.wantsCaptionReplies, false);
        assert.equal(h.flow.handleCaptionReply('Bo Chen', 'LMA, I consent.', captionShots().shoot('bo')), null);
        await settleAll(h);
        assert.deepEqual(h.api.events, []);
        h.flow.stop();
    }
    const off = await harness({ deployment: { mode: 'off' } });
    assert.equal(off.flow.usesCaptions, false, 'no consent flow, so no captions for it');
    off.flow.stop();
    assert.equal(effectiveConsentSettings({}).readCaptionReplies, true);
    assert.equal(effectiveConsentSettings({ readCaptionReplies: 'no' }).readCaptionReplies, true);
});

// ─── When the two signals disagree on who replied ──────────────────────────

const voiceEvents = (h: Harness) => (h.api.record?.Events ?? []).filter((e) => e.Source === 'voice');

test('an objection stops capture at once whichever signal hears it, and is recorded for the participant the captions name', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    // The listening session takes the speaker shown speaking, which lags: it names Dana.
    assert.equal(h.flow.handleSpeech('Dana Ruiz', 'LMA, I object.'), 'objection');
    assert.equal(h.capture.on, false, 'stopped before anything waits on the other signal');
    await settleAll(h);
    h.advance(2000);
    assert.equal(h.flow.handleCaptionReply('Sam Okafor', 'LMA, I object.', captionShots().shoot('sam')), 'objection');
    await settleAll(h);
    assert.equal(h.capture.on, false);
    assert.deepEqual(
        voiceEvents(h).map((e) => [e.ParticipantName, e.Decision, e.Signals, (e as { ListeningSpeakerDiffered?: boolean }).ListeningSpeakerDiffered]),
        [['Sam Okafor', 'objection', ['listening', 'captions'], true]],
        'one objection, for the participant the captions name, noting the listening named somebody else',
    );
    assert.ok(h.chat.includes("Correction: that objection was Sam Okafor's, as the meeting's captions show, not Dana Ruiz's."));
    const sent = h.api.events.find((e) => e.ConfirmsEventId);
    assert.equal(sent?.ListeningSpeakerDiffered, true);
    assert.ok(!JSON.stringify(sent).includes('Text'), 'the correction carries no words');
    h.flow.stop();
});

test('a consent is credited to the participant the captions name when the listening session heard it first under another name', async () => {
    let flow: MeetingConsentFlow | null = null;
    const waits: number[] = [];
    const h = await harness({
        deployment: OPT_IN_EACH,
        sleep: async (ms) => {
            waits.push(ms);
            // While the consent waits, the captions read the same reply under Sam's name.
            if (ms === CAPTION_CONSENT_WAIT_MS) flow?.handleCaptionReply('Sam Okafor', 'LMA, I consent.', captionShots().shoot('sam'));
        },
    });
    flow = h.flow;
    h.flow.setCaptionsOn(() => true);
    h.flow.noteAttendeeCount(3);
    h.flow.handleSpeech('Dana Ruiz', 'LMA, I consent.');
    await settleAll(h);
    assert.ok(waits.includes(CAPTION_CONSENT_WAIT_MS));
    assert.deepEqual(
        voiceEvents(h).map((e) => [e.ParticipantName, e.Signals, (e as { ListeningSpeakerDiffered?: boolean }).ListeningSpeakerDiffered]),
        [['Sam Okafor', ['listening', 'captions'], true]],
    );
    assert.ok(!h.api.events.some((e) => e.ParticipantName === 'Dana Ruiz'), 'Dana was never credited with it');
    h.flow.stop();
});

test('a consent the captions move to a participant who already consented is not recorded again, nor for the speaker the listening named', async () => {
    let flow: MeetingConsentFlow | null = null;
    const h = await harness({
        deployment: OPT_IN_EACH,
        sleep: async (ms) => {
            if (ms === CAPTION_CONSENT_WAIT_MS) flow?.handleCaptionReply('Sam Okafor', 'LMA, I consent.', captionShots().shoot('sam'));
        },
    });
    flow = h.flow;
    h.flow.setCaptionsOn(() => true);
    h.flow.noteAttendeeCount(3);
    await h.flow.handleChat('Sam Okafor', 'LMA, I consent');
    await settleAll(h);
    h.flow.handleSpeech('Dana Ruiz', 'LMA, I consent.');
    await settleAll(h);
    assert.deepEqual(
        (h.api.record?.Events ?? []).map((e) => [e.ParticipantName, e.Source]),
        [['Sam Okafor', 'chat']],
    );
    h.flow.stop();
});

test('a consent the listening session cannot attribute is not reported lost when the captions name who said it', async () => {
    let flow: MeetingConsentFlow | null = null;
    const h = await harness({
        deployment: OPT_IN_EACH,
        sleep: async (ms) => {
            if (ms === CAPTION_CONSENT_WAIT_MS) flow?.handleCaptionReply('Sam Okafor', 'LMA, I consent.', captionShots().shoot('sam'));
        },
    });
    flow = h.flow;
    h.flow.setCaptionsOn(() => true);
    h.flow.noteAttendeeCount(3);
    h.flow.handleSpeech(null, 'LMA, I consent.');
    await settleAll(h);
    assert.ok(!h.chat.some((m) => m.includes('could not tell who said it')));
    assert.deepEqual(voiceEvents(h).map((e) => [e.ParticipantName, e.Signals]), [['Sam Okafor', ['captions']]]);
    h.flow.stop();
});

test('a consent the captions credit first is never credited to the speaker the listening session names', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3);
    h.flow.handleCaptionReply('Sam Okafor', 'LMA, I consent.', captionShots().shoot('sam'));
    await settleAll(h);
    h.advance(1500);
    h.flow.handleSpeech('Dana Ruiz', 'LMA, I consent.');
    await settleAll(h);
    assert.deepEqual(
        voiceEvents(h).map((e) => [e.ParticipantName, e.Signals, (e as { ListeningSpeakerDiffered?: boolean }).ListeningSpeakerDiffered]),
        [['Sam Okafor', ['listening', 'captions'], true]],
    );
    assert.ok(!h.api.events.some((e) => e.ParticipantName === 'Dana Ruiz'));
    assert.ok(!h.chat.some((m) => m.startsWith('Correction')), 'nothing was said under the wrong name');
    h.flow.stop();
});

test('a consent heard only by the listening session is credited to the speaker it names, as without captions', async () => {
    const waits: number[] = [];
    const h = await harness({ deployment: OPT_IN_EACH, sleep: async (ms) => void waits.push(ms) });
    h.flow.setCaptionsOn(() => true);
    h.flow.noteAttendeeCount(2);
    h.flow.handleSpeech('Dana Ruiz', 'LMA, I consent.');
    await settleAll(h);
    assert.ok(waits.includes(CAPTION_CONSENT_WAIT_MS), 'it waited briefly for the captions');
    assert.deepEqual(voiceEvents(h).map((e) => [e.ParticipantName, e.Signals]), [['Dana Ruiz', ['listening']]]);
    h.flow.stop();

    const off = await harness({ deployment: OPT_IN_EACH, sleep: async (ms) => void waits.splice(0, waits.length, ms) });
    off.flow.setCaptionsOn(() => false);
    off.flow.noteAttendeeCount(2);
    waits.length = 0;
    off.flow.handleSpeech('Dana Ruiz', 'LMA, I consent.');
    await settleAll(off);
    assert.ok(!waits.includes(CAPTION_CONSENT_WAIT_MS), 'no wait where the captions are not read');
    assert.deepEqual(voiceEvents(off).map((e) => e.ParticipantName), ['Dana Ruiz']);
    off.flow.stop();
});

test('replies with different words from two participants are two replies, not one attributed differently', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3);
    h.flow.handleSpeech('Dana Ruiz', 'LMA, I consent.');
    h.flow.handleCaptionReply('Sam Okafor', 'LMA, I agree.', captionShots().shoot('sam'));
    await settleAll(h);
    assert.deepEqual(
        voiceEvents(h).map((e) => [e.ParticipantName, e.Signals]),
        [
            ['Dana Ruiz', ['listening']],
            ['Sam Okafor', ['captions']],
        ],
    );
    h.flow.stop();
});

test('caption lines are wanted while consent is awaited and while capturing, but not while paused from the chat', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(h.flow.usesCaptions, true);
    assert.equal(h.flow.wantsCaptionReplies, true, 'capturing');
    await h.flow.handleChat('Bo Chen', 'LMA pause');
    assert.equal(h.flow.wantsCaptionReplies, false, 'paused from the chat: transcription hears nothing either');
    await h.flow.handleChat('Bo Chen', 'LMA start');
    assert.equal(h.flow.wantsCaptionReplies, true);
    h.flow.stop();
    assert.equal(h.flow.wantsCaptionReplies, false, 'the meeting is over');

    const optIn = await harness({ deployment: OPT_IN_EACH });
    assert.equal(optIn.flow.held, true);
    assert.equal(optIn.flow.wantsCaptionReplies, true, 'consent is awaited, as the listening session listens');
    optIn.flow.stop();
});

test('a spoken reply heard by the listening session alone is recorded with that signal', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    h.flow.handleSpeech('Bo Chen', 'LMA, I consent.');
    await h.flow.syncRoster();
    await settleAll(h);
    assert.deepEqual(h.api.events.map((e) => e.Signals), [['listening']]);
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

// ─── Linking a spoken reply to the transcript speaker who gave it ──────────

const BO_LINE = { segmentId: 's2-vp-REMOTE-r1-g0-s4', channel: 'REMOTE', speaker: 'Bo Chen (spk_0)' };

test('a spoken reply is sent with the transcript line it was read from', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I object', BO_LINE), 'objection');
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.equal(event.Source, 'voice');
    assert.deepEqual(event.SpeakerLink, { SegmentId: BO_LINE.segmentId, Channel: 'REMOTE', Speaker: 'Bo Chen (spk_0)' });
    h.flow.stop();
});

test('a spoken consent is linked to a line without a voice label, compared as names are', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    h.flow.handleSpeech('bo  chen', 'LMA, I consent.', { ...BO_LINE, speaker: 'Bo Chen' });
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.equal(event.SpeakerLink?.Speaker, 'Bo Chen');
    h.flow.stop();
});

test('a reply is not linked to a line named after somebody else, or to no line', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    // The reply was attributed to Bo, its row to Ana: neither is taken as the other.
    h.flow.handleSpeech('Bo Chen', 'LMA, I object', { ...BO_LINE, speaker: 'Ana Silva (spk_1)' });
    await h.settle();
    assert.equal(h.api.events[h.api.events.length - 1].SpeakerLink, undefined);
    // An objection nobody can be named for has no speaker to link.
    const unnamed = await harness({ deployment: { mode: 'notify' } });
    unnamed.flow.handleSpeech(null, 'LMA, I object', { ...BO_LINE, speaker: 'Unknown (spk_0)' });
    await unnamed.settle();
    const event = unnamed.api.events[unnamed.api.events.length - 1];
    assert.equal(event.ParticipantName, UNKNOWN_SENDER);
    assert.equal(event.SpeakerLink, undefined);
    // What the consent listener hears while consent is awaited is no line at all.
    const listening = await harness({ deployment: OPT_IN_EACH });
    listening.flow.noteAttendeeCount(2);
    listening.flow.handleSpeech('Bo Chen', 'LMA, I consent.');
    await listening.settle();
    assert.equal(listening.api.events[listening.api.events.length - 1].SpeakerLink, undefined);
    listening.flow.stop();
    h.flow.stop();
    unnamed.flow.stop();
});

test('a chat reply without a sender id is not linked to a transcript speaker', async () => {
    resetPlatformSpeakers();
    notePlatformSpeaker('8:acs:bo', 'REMOTE', 'Bo Chen');
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'stop recording');
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.equal(event.Source, 'chat');
    assert.equal(event.SpeakerLink, undefined);
    h.flow.stop();
    resetPlatformSpeakers();
});

test('a chat reply is linked by its sender id to the speaker last written with it', async () => {
    resetPlatformSpeakers();
    notePlatformSpeaker('16778240', 'REMOTE', 'Bo Chen');
    notePlatformSpeaker('16778240', 'REMOTE', 'Bo Chen (spk_2)');
    const h = await harness({ deployment: { mode: 'notify' } });
    // The chat name differs from the speaker's: names are not compared.
    await h.flow.handleChat('Bo (guest)', 'stop recording', 16778240);
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.equal(event.Source, 'chat');
    assert.deepEqual(event.SpeakerLink, {
        Basis: 'platform_identity',
        PlatformParticipantId: '16778240',
        Channel: 'REMOTE',
        Speaker: 'Bo Chen (spk_2)',
    });
    h.flow.stop();
    resetPlatformSpeakers();
});

test('a chat reply whose sender id no row has carried is not linked', async () => {
    resetPlatformSpeakers();
    notePlatformSpeaker('8:acs:ana', 'REMOTE', 'Ana Silva');
    const h = await harness({ deployment: { mode: 'notify' } });
    await h.flow.handleChat('Bo Chen', 'stop recording', '8:acs:bo');
    await h.settle();
    assert.equal(h.api.events[h.api.events.length - 1].SpeakerLink, undefined);
    h.flow.stop();
    resetPlatformSpeakers();
});

test('a spoken reply is never linked by platform id', async () => {
    resetPlatformSpeakers();
    notePlatformSpeaker('8:acs:bo', 'REMOTE', 'Bo Chen');
    const h = await harness({ deployment: { mode: 'notify' } });
    h.flow.handleSpeech('Bo Chen', 'LMA, I object');
    await h.settle();
    assert.equal(h.api.events[h.api.events.length - 1].SpeakerLink, undefined);
    h.flow.stop();
    resetPlatformSpeakers();
});

test('speakerLinkFor keeps the line as stored and refuses anything else', () => {
    assert.deepEqual(speakerLinkFor(BO_LINE, 'bo chen'), {
        SegmentId: BO_LINE.segmentId,
        Channel: 'REMOTE',
        Speaker: 'Bo Chen (spk_0)',
    });
    assert.equal(speakerLinkFor(undefined, 'bo chen'), undefined);
    assert.equal(speakerLinkFor({ ...BO_LINE, segmentId: '' }, 'bo chen'), undefined);
    assert.equal(speakerLinkFor({ ...BO_LINE, speaker: ' ' }, 'bo chen'), undefined);
    assert.equal(speakerLinkFor({ ...BO_LINE, speaker: 'Bo Chen (spk_0) and Ana' }, 'bo chen'), undefined);
    assert.equal(speakerLinkFor(BO_LINE, ''), undefined);
});

test('a named speaker counts as present, so the each-participant rule can be met by speaking', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, sendersHidden: true });
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    assert.deepEqual(h.api.record?.Participants, [`${UNIDENTIFIED_PARTICIPANT} 1`, `${UNIDENTIFIED_PARTICIPANT} 2`]);
    h.flow.handleSpeech('Bo Chen', 'I agree, LMA');
    h.flow.handleSpeech('Cy Diaz', 'LMA consent');
    await h.settle();
    await h.flow.syncRoster();
    await h.settle();
    assert.deepEqual(h.api.record?.Participants, ['Bo Chen', 'Cy Diaz']);
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

test('a spoken consent whose speaker cannot be named is not recorded, and the chat says so', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    assert.equal(h.flow.handleSpeech(null, 'LMA consent'), 'consent');
    assert.equal(h.flow.handleSpeech('Unknown', 'LMA, I agree'), 'consent', 'a placeholder speaker is nobody');
    await h.settle();
    assert.deepEqual(h.api.events, []);
    assert.equal(
        h.chat.filter((m) => m === 'Live Meeting Assistant heard consent said aloud but could not tell who said it, so it was not recorded.').length,
        2,
    );
    assert.equal(h.capture.on, false);
    h.flow.stop();
});

test('a spoken objection stops capture before handleSpeech returns and is recorded with source voice', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(h.capture.on, true);
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, stop recording!'), 'objection');
    assert.equal(h.capture.on, false, 'held synchronously, before any result after it is written');
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.deepEqual([event.ParticipantName, event.Decision, event.Source], ['Bo Chen', 'objection', 'voice']);
    assert.ok(h.chat.some((m) => m.startsWith('Bo Chen objected. Live Meeting Assistant has stopped recording')));
    assert.equal(h.capture.listening, true, 'listens for the objector to consent again');

    h.flow.handleSpeech('Bo Chen', 'LMA, I consent');
    await h.settle();
    assert.equal(h.capture.on, true, 'the objector consented aloud, so capture resumes');
    assert.equal(h.capture.listening, false);
    h.flow.stop();
});

test('a spoken objection whose speaker cannot be named still stops capture, recorded for Unidentified participant', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    h.flow.handleSpeech(null, 'LMA, please stop recording now');
    assert.equal(h.capture.on, false);
    await h.settle();
    const event = h.api.events[h.api.events.length - 1];
    assert.deepEqual([event.ParticipantName, event.Decision, event.Source], ['Unidentified participant', 'objection', 'voice']);
    h.flow.stop();
});

test('the same objection said aloud and typed in the chat is acted on once', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    h.flow.handleSpeech('Bo Chen', 'LMA, I object');
    await h.settle();
    assert.equal(await h.flow.handleChat('Bo Chen', 'I object.'), true, 'still read as a reply, not as chat');
    // On the Teams browser join the chat shows no sender.
    assert.equal(await h.flow.handleChat(null, 'I object'), true);
    await h.settle();
    assert.equal(h.api.events.filter((e) => e.Decision === 'objection').length, 1);
    assert.equal(h.chat.filter((m) => m.includes('objected. Live Meeting Assistant has stopped')).length, 1);

    // Somebody else's objection is their own.
    await h.flow.handleChat('Cy Diaz', 'I object');
    await h.settle();
    assert.equal(h.api.events.filter((e) => e.Decision === 'objection').length, 2);
    h.flow.stop();
});

test("ordinary speech is not a reply, and the VP's own voice never is", async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const calls = h.api.calls.length;
    assert.equal(h.flow.handleSpeech('Bo Chen', "I don't agree with the roadmap"), null);
    assert.equal(h.flow.handleSpeech('Bo Chen', 'Let us record the demo twice.'), null);
    assert.equal(h.flow.handleSpeech('LMA', 'LMA, I object'), null, 'the VP identity');
    await h.settle();
    assert.equal(h.capture.on, true);
    assert.equal(h.api.calls.length, calls);
    h.flow.stop();
});

test('spoken replies are listened for exactly while capture is withheld, and listening stops before capture starts', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    assert.equal(h.capture.listening, true, 'from when the VP is in the meeting');
    h.flow.noteAttendeeCount(2);
    h.flow.handleSpeech('Bo Chen', 'LMA consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.listening, false);
    const off = h.log.lastIndexOf('listen:off');
    assert.ok(off !== -1 && off < h.log.lastIndexOf('release'), 'closed before capture is released');
    h.flow.stop();
    assert.equal(h.capture.listening, false);
});

test('a VP that leaves after an objection does not start listening', async () => {
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true } });
    h.flow.handleSpeech('Bo Chen', 'LMA, I object');
    await h.settle();
    // Leaving follows the goodbye, a few turns after the objection is written.
    for (let i = 0; i < 20 && h.left.length === 0; i += 1) await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(h.left, ['Bo Chen']);
    assert.ok(!h.log.includes('listen:on'));
    h.flow.stop();
});

test('every notice is followed by one line giving the typed and spoken reply in one form', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.ok(h.chat.includes('Type or say "LMA, I consent" or "LMA, I object".'), h.chat.join('\n'));
    // The notice, then the line; and the line is what was recorded as posted.
    const notice = h.chat.findIndex((m) => m.includes('If you do not agree, say so'));
    assert.ok(notice >= 0 && h.chat[notice + 1] === 'Type or say "LMA, I consent" or "LMA, I object".', h.chat.join('\n'));
    assert.ok(h.api.noticeTexts.some((text) => text.endsWith('Type or say "LMA, I consent" or "LMA, I object".')));
    assert.ok(!h.chat.some((m) => /takes effect when .* records it in LMA/.test(m)));
    h.flow.stop();
});

for (const engine of ['transcribe', 'microvm'] as const) {
    test(`text heard while consent is awaited is not forwarded: nothing reaches the Kinesis writer before consent is granted (${engine})`, async () => {
        const writes: string[] = [];
        const manager = kinesisStreamManager as unknown as { sendRecord: (record: { EventType: string }) => Promise<void> };
        const sendRecord = manager.sendRecord;
        manager.sendRecord = async (record) => {
            writes.push(record.EventType);
        };
        const lines: string[] = [];
        setLogLevel('debug');
        setLogSink((line) => lines.push(line));
        try {
            const state = {
                onFinal: null as ((result: HeardResult) => void) | null,
                feed: null as ((pcm: Buffer) => void) | null,
                opened: [] as string[],
                closed: 0,
            };
            const open = (kind: string) => async (onFinal: (result: HeardResult) => void) => {
                state.opened.push(kind);
                state.onFinal = onFinal;
                return { push: () => undefined, close: async () => void (state.closed += 1) };
            };
            const engines: ListenerEngines = {
                resolveEngine: async () => engine,
                openTranscribe: open('transcribe'),
                openMicrovm: open('microvm'),
                captureMeetingAudio: (onPcm) => {
                    state.feed = onPcm;
                    return () => {
                        state.feed = null;
                    };
                },
            };
            const holder: { flow?: MeetingConsentFlow } = {};
            const listener = new ConsentListener({
                engines,
                ownIdentities: ['LMA'],
                lagSeconds: () => 0,
                onHeard: (heard) => holder.flow?.handleSpeech(heard.speaker, heard.text),
                sleep: async () => undefined,
            });
            const h = await harness({
                deployment: OPT_IN_EACH,
                listen: (on) => (on ? listener.start() : void listener.stop()),
            });
            holder.flow = h.flow;
            for (let i = 0; i < 100 && !state.feed; i += 1) await new Promise((resolve) => setImmediate(resolve));
            assert.deepEqual(state.opened, [engine]);
            h.flow.noteAttendeeCount(2);
            state.feed!(Buffer.alloc(64000));
            noteParticipantSeen('Bo Chen');
            state.feed!(Buffer.alloc(64000));
            const heardBefore = state.onFinal!;
            heardBefore({ text: 'The acquisition closes on Friday.', startSec: 2.1, endSec: 3.4 });
            heardBefore({ text: 'LMA, I consent.', startSec: 3.5, endSec: 3.9 });
            await h.flow.syncRoster();
            await h.settle();
            await listener.stop();

            assert.equal(h.capture.on, true, 'consent was granted');
            assert.equal(state.closed, 1, 'the listening session was closed');
            assert.equal(state.feed, null, 'and its capture of the meeting audio stopped');
            assert.deepEqual(writes, [], 'nothing heard while consent was awaited reached the Kinesis writer');
            assert.deepEqual(
                h.api.events.map((e) => [e.ParticipantName, e.Decision, e.Source, e.Text]),
                [['Bo Chen', 'consent', 'voice', 'LMA, I consent.']],
                'only the reply was kept',
            );
            // A result the closed session still delivers is dropped.
            heardBefore({ text: 'LMA object', startSec: 4, endSec: 4.5 });
            await h.settle();
            assert.equal(h.capture.on, true);
            assert.deepEqual(writes, []);
            for (const where of [lines.join('\n'), h.chat.join('\n'), JSON.stringify(h.api.calls)]) {
                assert.ok(!where.includes('acquisition'), 'what was heard is not logged, posted or sent anywhere');
            }
            h.flow.stop();
        } finally {
            manager.sendRecord = sendRecord;
            setLogSink(null);
            setLogLevel(undefined);
        }
    });
}

test('a spoken objection phrase not addressed to LMA does not stop capture', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    const calls = h.api.calls.length;
    for (const said of ['I object.', 'Stop recording!', "I don't agree.", 'I do not consent']) {
        assert.equal(h.flow.handleSpeech('Bo Chen', said), null, said);
    }
    await h.settle();
    assert.equal(h.capture.on, true);
    assert.equal(h.api.calls.length, calls);
    h.flow.stop();
});

test('at DEBUG only, a spoken utterance close to a reply that is not read as one is logged, cut short', async () => {
    const lines: string[] = [];
    setLogSink((line) => lines.push(line));
    try {
        for (const level of ['info', 'debug'] as const) {
            lines.length = 0;
            setLogLevel(level);
            const h = await harness({ deployment: OPT_IN_EACH });
            h.flow.noteAttendeeCount(2);
            const long = `LMA, I can sent ${'x'.repeat(300)}`;
            assert.equal(h.flow.handleSpeech('Bo Chen', 'EMA, I contend.'), null);
            assert.equal(h.flow.handleSpeech('Bo Chen', long), null);
            assert.equal(h.flow.handleSpeech('Bo Chen', 'The acquisition closes on Friday.'), null);
            assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, I can send.'), 'consent');
            await h.settle();
            const logged = lines.filter((line) => line.includes('close to a reply was not read as one'));
            if (level === 'info') {
                assert.deepEqual(logged, [], 'nothing heard is logged at INFO');
            } else {
                assert.equal(logged.length, 2, logged.join('\n'));
                assert.ok(logged[0].includes('EMA, I contend.'), logged[0]);
                assert.ok(logged[1].includes(long.slice(0, 200)) && !logged[1].includes(long.slice(0, 201)), 'cut to 200 characters');
            }
            for (const line of lines) {
                assert.ok(!line.includes('acquisition'), 'ordinary speech is not logged');
                assert.ok(!line.includes('I can send'), 'a reply read as one is not logged as a miss');
            }
            h.flow.stop();
        }
    } finally {
        setLogSink(null);
        setLogLevel(undefined);
    }
});

test('a spoken consent phrase not addressed to LMA is not recorded', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    assert.equal(h.flow.handleSpeech('Bo Chen', 'I consent.'), null);
    assert.equal(h.flow.handleSpeech('Bo Chen', 'I agree'), null);
    await h.settle();
    assert.deepEqual(h.api.events, []);
    assert.equal(h.capture.on, false);
    h.flow.stop();
});

test('a bare phrase typed in the chat is still a reply', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal(await h.flow.handleChat('Bo Chen', 'I object'), true);
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.equal(h.api.events[0].Source, 'chat');
    h.flow.stop();
});

test('with Read spoken replies off, no listener is started and no audio is sent', async () => {
    const opened: string[] = [];
    let captured = 0;
    const engines: ListenerEngines = {
        resolveEngine: async () => 'transcribe',
        openTranscribe: async () => {
            opened.push('transcribe');
            return { push: () => undefined, close: async () => undefined };
        },
        openMicrovm: async () => null,
        captureMeetingAudio: () => {
            captured += 1;
            return () => undefined;
        },
    };
    const listener = new ConsentListener({ engines, ownIdentities: [], lagSeconds: () => 0, sleep: async () => undefined });
    const h = await harness({
        deployment: { ...OPT_IN_EACH, readSpokenReplies: false },
        listen: (on) => (on ? listener.start() : void listener.stop()),
    });
    h.flow.noteAttendeeCount(2);
    h.flow.handleSpeech('Bo Chen', 'LMA, I object');
    for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(h.flow.readsSpokenReplies, false);
    assert.ok(!h.log.includes('listen:on'), 'never asked to listen');
    assert.deepEqual(opened, []);
    assert.equal(captured, 0, 'no meeting audio captured for listening');
    assert.deepEqual(h.api.events, [], 'a spoken objection is not read');
    assert.ok(
        h.chat.includes(
            'Type "LMA, I consent" or "LMA, I object" in this chat. An objection made out loud takes effect when Ana Silva records it in LMA.',
        ),
        h.chat.join('\n'),
    );
    assert.ok(!h.chat.some((m) => m.includes('Type or say')));
    assert.equal(
        consentHelpLine(),
        'Meeting consent: type in this chat "LMA, I consent" to agree to recording and transcription, or "LMA, I object" to object.',
        'LMA help names the chat only',
    );
    h.flow.stop();
});

test('with Read spoken replies off, spoken objections are not read from live results', async () => {
    const h = await harness({ deployment: { mode: 'notify', readSpokenReplies: false } });
    assert.equal(h.flow.handleSpeech('Bo Chen', 'LMA, stop recording'), null);
    await h.settle();
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

test('with Read spoken replies on, the flow listens while consent is awaited and LMA help names speaking', async () => {
    const h = await harness({ deployment: { ...OPT_IN_EACH, readSpokenReplies: true } });
    assert.equal(h.flow.readsSpokenReplies, true);
    assert.equal(h.capture.listening, true);
    assert.ok(consentHelpLine().includes('type or say "LMA, I consent"'), consentHelpLine());
    h.flow.stop();
});

test('when the Meeting Consent section cannot be read, spoken replies are not read', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, sectionUnreadable: true });
    assert.equal(h.flow.held, true, 'capture is withheld, as for an unknown mode');
    assert.equal(h.flow.readsSpokenReplies, false);
    assert.ok(!h.log.includes('listen:on'));
    h.flow.stop();
});

test('the screenshots taken when the record is granted are noted for the event that granted it', () => {
    const record = (events: Array<[string, string, string?]>): ConsentRecord => ({
        Events: events.map(([ParticipantName, Decision, Source]) => ({ ParticipantName, Decision, Source: Source ?? 'chat' })),
    });
    assert.equal(grantEvidenceNote(record([]), 'notify'), 'after the notice was posted');
    // Opt-in: the consent that completed the grant, first or again after a newcomer consented.
    assert.equal(grantEvidenceNote(record([['Bo Chen', 'consent']]), 'opt_in'), 'when Bo Chen consented');
    assert.equal(
        grantEvidenceNote(record([['Bo Chen', 'consent'], ['Jeremy Feldman', 'consent', 'voice']]), 'opt_in'),
        'when Jeremy Feldman consented',
    );
    // Owner attests: the attestation granted it, not a participant's reply.
    assert.equal(
        grantEvidenceNote({ ...record([['Bo Chen', 'consent'], ['Ana Silva', 'consent', 'attestation']]), Rule: 'owner_attests' }, 'opt_in'),
        'when consent was granted',
    );
    assert.equal(grantEvidenceNote(record([]), 'opt_in'), 'when consent was granted');
    assert.equal(
        grantEvidenceNote(record([['Bo Chen', 'objection'], ['Cy Diaz', 'consent'], ['Bo Chen', 'consent', 'voice']]), 'notify'),
        'when Bo Chen consented',
    );
    assert.equal(
        grantEvidenceNote(record([['Bo Chen', 'consent'], ['Bo Chen', 'objection'], ['Ana Silva', 'consent', 'attestation']]), 'opt_in'),
        'when recording resumed',
        'an attestation is not a consent that withdraws an objection',
    );
    // The event named is the one the images are stored against.
    const spoken = grantEvidenceSubject(record([['Bo Chen', 'consent'], ['Jeremy Feldman', 'consent', 'voice']]), 'opt_in');
    assert.equal(spoken.event?.ParticipantName, 'Jeremy Feldman');
    assert.equal(checkedForEvent(spoken.event), false);
    assert.equal(grantEvidenceSubject(record([]), 'notify').event, null);
});

test('describeWaiting names people and counts unidentified seats', () => {
    assert.equal(describeWaiting(['Bo Chen']), 'Bo Chen');
    assert.equal(describeWaiting(['Bo Chen', 'Cy Diaz', `${UNIDENTIFIED_PARTICIPANT} 1`, `${UNIDENTIFIED_PARTICIPANT} 2`]), 'Bo Chen, Cy Diaz and 2 unidentified participants');
});

test('a VP recording video asks for the video sentence, and posts and records the notice with it', async () => {
    const h = await harness({ deployment: { mode: 'notify' }, videoRecorded: true });
    assert.equal(h.api.starts[0]?.IncludesVideo, true);
    const sentence = DEFAULT_CONSENT_SETTINGS.videoNoticeText;
    assert.ok(h.chat.some((m) => m.includes(sentence)), h.chat.join('\n'));
    assert.ok(h.api.noticeTexts[0]?.includes(sentence), 'the notice recorded says the video is recorded');
    h.flow.stop();
});

test('a VP recording no video posts and records the notice without the video sentence', async () => {
    const h = await harness({ deployment: { mode: 'notify' } });
    assert.equal('IncludesVideo' in (h.api.starts[0] ?? {}), false);
    const sentence = DEFAULT_CONSENT_SETTINGS.videoNoticeText;
    assert.ok(!h.chat.some((m) => m.includes(sentence)), h.chat.join('\n'));
    assert.ok(!(h.api.noticeTexts[0] ?? '').includes(sentence));
    h.flow.stop();
});

test("the notice rendered without the API ends with the deployment's video sentence when video is recorded", () => {
    const settings = effectiveConsentSettings({ mode: 'notify', videoNoticeText: 'Video too.' });
    assert.equal(settings.videoNoticeText, 'Video too.');
    assert.equal(effectiveConsentSettings({ videoNoticeText: '  ' }).videoNoticeText, DEFAULT_CONSENT_SETTINGS.videoNoticeText);
});

// ─── Consent given in advance ───────────────────────────────────────────────

/**
 * The resolver's part, as the meeting consent resolver plays it: when the VP
 * lists who is present, an attendee with no reply whose name is covered by a
 * consent given in advance gets a consent of source pre_meeting.
 */
class AdvanceApi extends FakeApi {
    covered = new Set<string>();
    private seq = 0;

    async setParticipants(names: string[]): Promise<ConsentRecord | null> {
        const replied = new Set((this.record?.Events ?? []).map((e) => normalizeParticipantName(e.ParticipantName)));
        const fresh = names.filter((name) => this.covered.has(name) && !replied.has(normalizeParticipantName(name)));
        if (this.record && fresh.length) {
            this.record.Events = [
                ...(this.record.Events ?? []),
                ...fresh.map((name) => ({ EventId: `pre${++this.seq}`, ParticipantName: name, Decision: 'consent', Source: 'pre_meeting' })),
            ];
        }
        return super.setParticipants(names);
    }

    /** The person withdrew it on My consents, and the resolver recorded it for this meeting. */
    withdraw(name: string): void {
        (this.record as ConsentRecord).Events = [
            ...((this.record as ConsentRecord).Events ?? []),
            { EventId: `w${++this.seq}`, ParticipantName: name, Decision: 'objection', Source: 'pre_meeting' },
        ];
    }
}

const ADVANCE_LINE_TWO = 'Consent given in advance is on record for Bo Chen and Cy Diaz. Anyone can still object: "LMA, I object".';

test('the line naming attendees covered in advance lists display names and says anyone can object', () => {
    assert.equal(
        advanceConsentLine(['Bo Chen'], 'I object'),
        'Consent given in advance is on record for Bo Chen. Anyone can still object: "LMA, I object".',
    );
    assert.equal(advanceConsentLine(['Bo Chen', 'Cy Diaz'], 'I object'), ADVANCE_LINE_TWO);
    const many = Array.from({ length: 12 }, (_, i) => `P${i + 1}`);
    assert.match(advanceConsentLine(many, 'I object'), /for P1, P2, P3, P4, P5, P6, P7, P8, P9, P10 and 2 others\./);
});

test('a consent given in advance counts only while the attendee has no other reply', () => {
    const record: ConsentRecord = {
        Participants: ['Bo Chen', 'Cy Diaz'],
        Events: [
            { ParticipantName: 'Bo Chen', Decision: 'objection', Source: 'chat' },
            { ParticipantName: 'Bo Chen', Decision: 'consent', Source: 'pre_meeting' },
            { ParticipantName: 'Cy Diaz', Decision: 'consent', Source: 'pre_meeting' },
        ],
    };
    assert.equal(latestDecisions(record).get('bo chen'), 'objection');
    assert.deepEqual(coveredInAdvance(record), ['Cy Diaz']);
});

test('opt-in: capture starts once everyone present is covered, after the notice, which names them', async () => {
    const api = new AdvanceApi({ mode: 'opt_in', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen', 'Cy Diaz']);
    const names = ['Bo Chen', 'Cy Diaz'];
    const h = await harness({ deployment: OPT_IN_EACH, api, readRoster: async () => names });
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true, 'everyone present is covered');
    const noticeAt = h.chat.findIndex((m) => m.includes('would like to record and transcribe'));
    const lineAt = h.chat.indexOf(ADVANCE_LINE_TWO);
    assert.ok(noticeAt >= 0, 'the notice is posted');
    assert.ok(lineAt > noticeAt, h.chat.join('\n'));
    assert.ok(api.noticeTexts.includes(ADVANCE_LINE_TWO), 'the line is recorded with the notices');
    h.flow.stop();
});

test('opt-in: an attendee not covered is still asked, and the line names only those covered', async () => {
    const api = new AdvanceApi({ mode: 'opt_in', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen']);
    const names = ['Bo Chen', 'Cy Diaz'];
    const h = await harness({ deployment: OPT_IN_EACH, api, readRoster: async () => names });
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(h.chat.includes('Consent given in advance is on record for Bo Chen. Anyone can still object: "LMA, I object".'));
    await h.flow.handleChat('Cy Diaz', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

test('an objection wins over a consent given in advance', async () => {
    const api = new AdvanceApi({ mode: 'opt_in', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen']);
    const names = ['Bo Chen'];
    const h = await harness({ deployment: OPT_IN_EACH, api, readRoster: async () => names });
    h.flow.noteAttendeeCount(2);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.equal(api.record?.Status, 'objected');
    h.flow.stop();
});

test('a consent given in advance withdrawn during the meeting stops capture as an objection', async () => {
    const api = new AdvanceApi({ mode: 'notify', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen']);
    const names = ['Bo Chen'];
    const h = await harness({ deployment: { mode: 'notify' }, api, readRoster: async () => names });
    h.flow.noteAttendeeCount(2);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    api.withdraw('Bo Chen');
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(
        h.chat.some((m) => m.startsWith('Bo Chen withdrew the consent they gave in advance.')),
        h.chat.join('\n'),
    );
    h.flow.stop();
});

// ─── Leaving after an objection, whatever its source ────────────────────────

const GOODBYE = 'Live Meeting Assistant has left the room.';

/** The flow's 30-second cap on the evidence wait never runs out; every other wait is over at once. */
const evidenceOnlySleep = (ms: number): Promise<void> => (ms >= 30_000 ? new Promise<void>(() => {}) : Promise.resolve());

/**
 * Lets the flow's background work (a leave its caller does not wait for) run,
 * until `count` leaves have happened or 50 turns have passed. A test that
 * asserts there is no second leave passes 2, to give one the chance to happen.
 */
async function untilLeft(h: Harness, count = 1): Promise<void> {
    for (let i = 0; i < 50 && h.left.length < count; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

/** A gate the harness's screenshots wait on while it is closed. */
function screenshotGate(): { wait: () => Promise<void> | void; close: () => void; open: () => void } {
    let held: { promise: Promise<void>; resolve: () => void } | null = null;
    return {
        wait: () => held?.promise,
        close: () => {
            let resolve!: () => void;
            const promise = new Promise<void>((r) => (resolve = r));
            held = { promise, resolve };
        },
        open: () => {
            held?.resolve();
            held = null;
        },
    };
}

/** A notify meeting with Bo Chen, covered by a consent given in advance, and Dee Eng present. */
async function advanceHarness(options: Parameters<typeof harness>[0] = {}): Promise<{ h: Harness; api: AdvanceApi }> {
    const api = new AdvanceApi({ mode: 'notify', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen']);
    const deployment = { mode: 'notify', ...(options.deployment ?? {}) };
    const h = await harness({ ...options, deployment, api, readRoster: async () => ['Bo Chen', 'Dee Eng'] });
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    return { h, api };
}

test('with leaveOnObjection on, an objection recorded in LMA ends with the goodbye and the leave', async () => {
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true } });
    h.api.objectFromPage('Cy Diaz');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['Cy Diaz']);
    assert.equal(h.capture.on, false);
    const ack = h.chat.findIndex((m) => m.startsWith('An objection for Cy Diaz was recorded in LMA.'));
    assert.ok(ack >= 0 && h.chat[ack].endsWith('It will now leave the meeting.'), h.chat.join('\n'));
    assert.ok(h.chat.indexOf(GOODBYE) > ack, 'the goodbye follows the acknowledgement');
    assert.ok(!h.log.includes('listen:on'), 'a VP about to leave does not listen for replies');
    h.flow.stop();
});

test('with leaveOnObjection on, a consent given in advance withdrawn during the meeting ends with the goodbye and the leave', async () => {
    const { h, api } = await advanceHarness({ deployment: { leaveOnObjection: true } });
    api.withdraw('Bo Chen');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['Bo Chen']);
    assert.equal(h.capture.on, false);
    assert.ok(
        h.chat.some(
            (m) => m.startsWith('Bo Chen withdrew the consent they gave in advance.') && m.endsWith('It will now leave the meeting.'),
        ),
        h.chat.join('\n'),
    );
    assert.ok(h.chat.includes(GOODBYE));
    h.flow.stop();
});

test('with leaveOnObjection off, an objection recorded in LMA or a withdrawn advance consent leaves the VP in the meeting', async () => {
    const { h, api } = await advanceHarness({ deployment: { leaveOnObjection: false } });
    api.withdraw('Bo Chen');
    api.objectFromPage('Cy Diaz');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, []);
    assert.equal(h.capture.on, false);
    assert.ok(
        h.chat.includes('Bo Chen withdrew the consent they gave in advance. Live Meeting Assistant has stopped recording and transcribing.'),
        h.chat.join('\n'),
    );
    assert.ok(h.chat.includes('An objection for Cy Diaz was recorded in LMA. Live Meeting Assistant has stopped recording and transcribing.'));
    assert.ok(!h.chat.some((m) => m.includes('It will now leave the meeting.')));
    assert.ok(!h.chat.includes(GOODBYE));
    h.flow.stop();
});

test('after an objection recorded in LMA the VP leaves only once its evidence screenshots are stored', async () => {
    const gate = screenshotGate();
    const h = await harness({
        deployment: { mode: 'notify', leaveOnObjection: true },
        sleep: evidenceOnlySleep,
        screenshotsWait: gate.wait,
    });
    const before = h.uploads.length;
    gate.close();
    h.api.objectFromPage('Cy Diaz');
    await h.flow.pollOnce();
    for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(h.left, [], 'still waiting for the screenshots');
    assert.ok(!h.chat.includes(GOODBYE), 'no goodbye before the screenshots');
    gate.open();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['Cy Diaz']);
    assert.deepEqual(h.uploadsWhenLeft, [before + 2], 'both screenshots were stored before the VP left');
    assert.deepEqual(h.api.notes.slice(-2), [
        'Meeting chat after an objection for Cy Diaz was recorded in LMA',
        'Participant list after an objection for Cy Diaz was recorded in LMA',
    ]);
    h.flow.stop();
});

test('where no screenshots are kept for an objection made outside the chat, the VP still leaves after it', async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    api.keepEvidence = false;
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true }, api, sleep: evidenceOnlySleep });
    const before = h.uploads.length;
    h.api.objectFromPage('Cy Diaz');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['Cy Diaz']);
    assert.equal(h.uploads.length, before, 'an unchecked screenshot is not stored where evidence is not kept');
    assert.ok(h.chat.includes(GOODBYE));
    h.flow.stop();
});

test('several objections on the record at once make the VP say goodbye and leave once', async () => {
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true } });
    h.api.objectFromPage('Cy Diaz');
    h.api.objectFromPage('Dee Eng');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h, 2);
    assert.deepEqual(h.left, ['Dee Eng']);
    assert.equal(h.chat.filter((m) => m.endsWith('It will now leave the meeting.')).length, 1, h.chat.join('\n'));
    assert.equal(h.chat.filter((m) => m === GOODBYE).length, 1);
    await h.flow.handleChat('Eli Fox', 'I object');
    await h.settle();
    await untilLeft(h, 2);
    assert.equal(h.left.length, 1, 'a later objection in the chat does not leave again');
    h.flow.stop();
});

test('an objection on the record that names nobody leaves with no objector name, so the exit detail says a participant', async () => {
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true } });
    h.api.objectFromPage('');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['']);
    assert.ok(h.chat.some((m) => m.startsWith('An objection for A participant was recorded in LMA.')), h.chat.join('\n'));
    h.flow.stop();
});

test('a withdrawal that arrives after the VP has decided to leave posts nothing more and does not leave again', async () => {
    const gate = screenshotGate();
    const { h, api } = await advanceHarness({
        deployment: { leaveOnObjection: true },
        sleep: evidenceOnlySleep,
        screenshotsWait: gate.wait,
    });
    // The chat objection's screenshots are held, so the VP is between deciding to leave and leaving.
    gate.close();
    const objected = h.flow.handleChat('Dee Eng', 'I object');
    for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(h.left, [], 'waiting for the objection screenshots');
    const posted = h.chat.length;
    api.withdraw('Bo Chen');
    await h.flow.pollOnce();
    assert.equal(h.chat.length, posted, h.chat.slice(posted).join('\n'));
    gate.open();
    await objected;
    await h.settle();
    await untilLeft(h, 2);
    assert.deepEqual(h.left, ['Dee Eng']);
    assert.equal(h.chat.filter((m) => m === GOODBYE).length, 1);
    assert.equal(h.capture.on, false);
    h.flow.stop();
});

/** A record that already holds an objection, as a VP that restarted, or one launched after it, finds it. */
function recordWithObjection(api: FakeApi): void {
    api.record = {
        Mode: 'notify',
        Rule: null,
        Status: 'objected',
        CaptureAllowed: false,
        NoticeText: 'Ana Silva is using Live Meeting Assistant to record and transcribe this meeting (Weekly sync).',
        NoticePostedAt: '2026-11-02T09:50:00.000Z',
        Participants: ['Cy Diaz'],
        Events: [{ EventId: 'old1', ParticipantName: 'Cy Diaz', Decision: 'objection', Source: 'ui' }],
        Evidence: [],
        Version: 3,
    };
}

test('an objection already on the record when the VP starts does not make it leave; a new one does', async () => {
    const api = new FakeApi({ mode: 'notify', rule: 'each_participant' });
    recordWithObjection(api);
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true }, api });
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, []);
    assert.equal(h.capture.on, false, 'capture stays withheld, as the record says');
    assert.ok(!h.chat.some((m) => m.includes('was recorded in LMA')), h.chat.join('\n'));
    h.api.objectFromPage('Dee Eng');
    await h.flow.pollOnce();
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['Dee Eng']);
    h.flow.stop();
});

/** Has an objection recorded in LMA between the start answer and the first read of the record. */
class ObjectionAfterStartApi extends FakeApi {
    private reads = 0;

    async get() {
        this.reads += 1;
        if (this.reads === 1) this.objectFromPage('Cy Diaz');
        return super.get();
    }
}

test('an objection recorded after the start answer, before the first read of the record, is acted on', async () => {
    const api = new ObjectionAfterStartApi({ mode: 'notify', rule: 'each_participant' });
    const h = await harness({ deployment: { mode: 'notify', leaveOnObjection: true }, api });
    await h.settle();
    await untilLeft(h);
    assert.deepEqual(h.left, ['Cy Diaz']);
    assert.ok(h.chat.some((m) => m.startsWith('An objection for Cy Diaz was recorded in LMA.')), h.chat.join('\n'));
    h.flow.stop();
});

/** Runs the flow's record poll, and lets it finish, before answering the first read of the record. */
class PollFirstApi extends FakeApi {
    poll: (() => void) | null = null;
    private reads = 0;

    async get() {
        this.reads += 1;
        if (this.reads === 1 && this.poll) {
            this.poll();
            await new Promise((resolve) => setTimeout(resolve, 20));
        }
        return super.get();
    }
}

test('an objection already on the record is not taken for a new one by a poll that runs while the VP starts', async () => {
    const api = new PollFirstApi({ mode: 'notify', rule: 'each_participant' });
    recordWithObjection(api);
    const h = await harness({
        deployment: { mode: 'notify', leaveOnObjection: true },
        api,
        onPoll: (poll) => (api.poll = poll),
    });
    await h.settle();
    await untilLeft(h);
    assert.ok(api.calls.filter((c) => c === 'get').length >= 2, 'the poll read the record during the start');
    assert.deepEqual(h.left, []);
    assert.ok(!h.chat.some((m) => m.includes('was recorded in LMA')), h.chat.join('\n'));
    h.flow.stop();
});

// ─── Opt-in waits for the notice ────────────────────────────────────────────

test('opt-in: everyone present covered in advance is not captured until the notice is recorded as posted', async () => {
    const api = new AdvanceApi({ mode: 'opt_in', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen', 'Cy Diaz']);
    const names = ['Bo Chen', 'Cy Diaz'];
    let failing = true;
    const h = await harness({ deployment: OPT_IN_EACH, api, readRoster: async () => names, sendFails: () => failing });
    h.flow.noteAttendeeCount(3);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(api.record?.Status, 'pending');
    assert.equal(h.capture.on, false, 'everyone present is covered, but nobody has been asked');
    assert.equal(h.capture.releases, 0);
    failing = false;
    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    await h.settle();
    assert.ok(api.record?.NoticePostedAt, 'the notice is recorded once posted');
    assert.equal(h.capture.on, true, 'and capture starts then');
    h.flow.stop();
});

test('opt-in: a consent said aloud before the notice is posted waits for the notice', async () => {
    let failing = true;
    const h = await harness({
        deployment: { ...OPT_IN_EACH, readSpokenReplies: true },
        readRoster: async () => ['Bo Chen'],
        sendFails: () => failing,
    });
    h.flow.noteAttendeeCount(2);
    await h.flow.syncRoster();
    await h.flow.handleChat('Bo Chen', 'LMA, I consent');
    await h.settle();
    assert.equal(h.api.record?.Status, 'pending');
    assert.equal(h.capture.on, false);
    assert.equal(h.details[h.details.length - 1], NOTICE_PENDING_DETAIL);
    failing = false;
    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

test('opt-in: capture is withheld while the notice is not on the record, whatever CaptureAllowed says', async () => {
    grantsWithoutNotice = true;
    try {
        const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' }, sendFails: () => true });
        h.api.attest();
        await h.flow.pollOnce();
        await h.settle();
        assert.equal(h.api.record?.CaptureAllowed, true, 'the record answers as a resolver that does not check the notice');
        assert.equal(h.capture.on, false, 'the VP does not capture on it');
        assert.equal(h.details[h.details.length - 1], NOTICE_PENDING_DETAIL);
        h.flow.stop();
    } finally {
        grantsWithoutNotice = false;
    }
});

test('opt-in: with the chat turned off before the notice was posted, the attestation does not start capture', async () => {
    const h = await harness({
        deployment: { mode: 'opt_in', consentRule: 'owner_attests', readSpokenReplies: true },
        sendFails: () => true,
        chatTurnedOff: () => true,
    });
    h.api.attest();
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.api.record?.Status, 'pending');
    assert.equal(h.capture.on, false);
    assert.equal(h.capture.releases, 0);
    assert.equal(h.details[h.details.length - 1], NOTICE_CHAT_OFF_DETAIL);
    assert.ok(!h.api.calls.includes('recordNotice'));
    h.flow.stop();
});

test('opt-in: a notice whose attempts are used up leaves capture withheld, and the detail line says why', async () => {
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' }, screenshots: false, sendFails: () => true });
    for (let i = 0; i < MAX_NOTICE_ATTEMPTS + 2; i += 1) {
        h.advance(NOTICE_RETRY_MS);
        await h.flow.pollOnce();
    }
    h.api.attest();
    await h.flow.pollOnce();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.equal(h.details[h.details.length - 1], NOTICE_NOT_POSTED_DETAIL);
    h.flow.stop();
});

test('opt-in: a notice write that keeps failing is tried again at most once per retry interval', async () => {
    const api = new FakeApi({ mode: 'opt_in', rule: 'owner_attests' });
    let failures = 0;
    api.recordNotice = async () => {
        failures += 1;
        throw new Error('recordMeetingConsentNotice failed');
    };
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' }, api, screenshots: false });
    const first = failures;
    for (let i = 0; i < 5; i += 1) await h.flow.pollOnce();
    assert.equal(failures, first + 1, 'once on the first poll, not on every poll');
    h.advance(NOTICE_RETRY_MS);
    await h.flow.pollOnce();
    assert.equal(failures, first + 2, 'again once the interval has passed');
    assert.equal(h.capture.on, false);
    h.flow.stop();
});

test('opt-in: an objection awaiting its record keeps its detail line when the notice attempts run out', async () => {
    let failRecordEvent = true;
    const api = new FakeApi({ mode: 'opt_in', rule: 'each_participant' });
    const recordEvent = api.recordEvent.bind(api);
    api.recordEvent = async (input) => {
        if (failRecordEvent) throw new Error('recordMeetingConsentEvent failed');
        return recordEvent(input);
    };
    const h = await harness({ deployment: OPT_IN_EACH, api, screenshots: false, sendFails: (m) => m.some((x) => x.includes('would like to record')) });
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    for (let i = 0; i < MAX_NOTICE_ATTEMPTS + 2; i += 1) {
        h.advance(NOTICE_RETRY_MS);
        await h.flow.pollOnce();
    }
    await h.settle();
    assert.equal(h.details[h.details.length - 1], 'Not recording: a participant objected to recording.');
    assert.ok(!h.details.includes(NOTICE_NOT_POSTED_DETAIL), h.details.join('\n'));
    failRecordEvent = false;
    h.flow.stop();
});

test('opt-in: the line naming attendees covered in advance is recorded only after the notice', async () => {
    const api = new AdvanceApi({ mode: 'opt_in', rule: 'each_participant' });
    api.covered = new Set(['Bo Chen']);
    let refuse = 1;
    const recordNotice = api.recordNotice.bind(api);
    api.recordNotice = async (text: string) => {
        if (refuse > 0) {
            refuse -= 1;
            throw new Error('recordMeetingConsentNotice failed');
        }
        return recordNotice(text);
    };
    const h = await harness({ deployment: OPT_IN_EACH, api, readRoster: async () => ['Bo Chen'] });
    h.flow.noteAttendeeCount(2);
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(api.record?.NoticePostedAt, undefined, 'the first write of the notice failed');
    assert.deepEqual(api.noticeTexts, [], 'and nothing else was recorded as a notice before it');
    assert.equal(h.capture.on, false);
    await h.flow.pollOnce();
    await h.settle();
    // Read again: the deepEqual above narrows the field's type to an empty list.
    const recorded: string[] = (api as FakeApi).noticeTexts;
    assert.ok(recorded[0].includes('would like to record and transcribe'), recorded.join('\n'));
    assert.ok(recorded.includes(ADVANCE_LINE_TWO.replace(' and Cy Diaz', '')), recorded.join('\n'));
    assert.equal(h.capture.on, true);
    h.flow.stop();
});

test('opt-in: a posted notice whose record write failed is recorded again on the next poll', async () => {
    const api = new FakeApi({ mode: 'opt_in', rule: 'owner_attests' });
    let refuse = 1;
    const recordNotice = api.recordNotice.bind(api);
    api.recordNotice = async (text: string) => {
        if (refuse > 0) {
            refuse -= 1;
            api.calls.push('recordNotice:failed');
            throw new Error('recordMeetingConsentNotice failed');
        }
        return recordNotice(text);
    };
    const h = await harness({ deployment: { mode: 'opt_in', consentRule: 'owner_attests' }, api });
    assert.ok(h.chat.some((m) => m.includes('Nothing is recorded')), 'the notice was posted');
    assert.equal(api.record?.NoticePostedAt, undefined);
    api.attest();
    await h.flow.pollOnce();
    await h.settle();
    assert.ok(api.record?.NoticePostedAt, 'recorded on the poll');
    assert.equal(api.calls.filter((c) => c === 'recordNotice').length, 1);
    assert.equal(h.capture.on, true);
    await h.flow.pollOnce();
    assert.equal(api.calls.filter((c) => c === 'recordNotice').length, 1, 'not recorded twice');
    h.flow.stop();
});

test('each participant: someone who consented and is still on a tile stays present when somebody joins', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3); // the VP, Bo Chen and Cy Diaz
    noteParticipantSeen('Bo Chen');
    noteParticipantSeen('Cy Diaz');
    await h.flow.syncRoster();
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    h.flow.noteAttendeeCount(4); // Dee Evans joins: the names seen before stop counting
    await h.flow.handleChat('Cy Diaz', 'I consent');
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, 'Bo is no longer counted as present, so somebody is still awaited');

    // Bo's tile is still on screen; a tile of somebody who has not consented adds nobody.
    h.flow.noteTilePresent('Eli Fox');
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.ok(!(h.api.record?.Participants ?? []).includes('Eli Fox'), 'a tile alone lists nobody new');
    assert.ok((h.api.record?.Participants ?? []).includes('Bo Chen'));
    assert.equal(h.capture.on, true, 'everyone present has consented');
});

test('a tile never counts for someone whose consent was not read', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(2);
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.ok(!(h.api.record?.Participants ?? []).includes('Bo Chen'));
});

// ─── The live view ──────────────────────────────────────────────────────────

const liveViewLog = (h: Harness): string[] => h.log.filter((entry) => entry === 'attach' || entry.startsWith('liveView:'));

test('opt-in: the live view is held from the moment the VP is in the meeting until capture is allowed', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, liveView: true });
    // Before the VP is in the meeting nothing is held, so a join that needs help can be watched.
    assert.deepEqual(liveViewLog(h), ['attach', 'liveView:hold']);
    h.flow.noteAttendeeCount(2); // the VP and Bo Chen
    noteParticipantSeen('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.deepEqual(liveViewLog(h), ['attach', 'liveView:hold'], 'held once, while consent is awaited');

    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, true);
    assert.deepEqual(liveViewLog(h), ['attach', 'liveView:hold', 'liveView:allow']);
});

test('opt-in: the live view is held again when an objection stops capture', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, liveView: true });
    h.flow.noteAttendeeCount(2);
    noteParticipantSeen('Bo Chen');
    await h.flow.syncRoster();
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, true);

    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.equal(h.capture.on, false);
    assert.deepEqual(liveViewLog(h), ['attach', 'liveView:hold', 'liveView:allow', 'liveView:hold']);
});

test('notify: the live view stays open while capture runs, and is held only while an objection stands', async () => {
    const h = await harness({ deployment: { mode: 'notify' }, liveView: true });
    assert.deepEqual(liveViewLog(h), ['attach']);
    await h.flow.handleChat('Bo Chen', 'I object');
    await h.settle();
    assert.deepEqual(liveViewLog(h), ['attach', 'liveView:hold']);
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.deepEqual(liveViewLog(h), ['attach', 'liveView:hold', 'liveView:allow']);
});

test('a live view hold the VNC server did not take is sent again at the next gate evaluation', async () => {
    const h = await harness({ deployment: OPT_IN_EACH, liveView: true, liveViewHoldFailsOnce: true });
    await h.flow.pollOnce();
    await h.settle();
    const sent = h.log.filter((e) => e === 'attach' || e.startsWith('liveView:'));
    // The failed hold is not taken as held: the next evaluation sends it again, and it is taken.
    assert.deepEqual(sent, ['attach', 'liveView:hold-failed', 'liveView:hold']);
    assert.equal(h.flow.liveViewHeld, true);
});

// ─── A newcomer who replies before the VP counts them ───────────────────────

/** Bo Chen is present and has consented; the VP counts two attendees. */
async function boHasConsented(h: Harness): Promise<void> {
    h.flow.noteAttendeeCount(2); // the VP and Bo Chen
    noteParticipantSeen('Bo Chen');
    await h.flow.syncRoster();
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.settle();
    assert.equal(h.capture.on, true);
}

test('each participant: a newcomer whose consent is read before the count rises is still counted', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    // Dee Evans replies at once, before the platform counts her.
    h.advance(5_000);
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.settle();
    h.advance(5_000);
    h.flow.noteAttendeeCount(3);
    h.flow.noteTilePresent('Bo Chen'); // Bo is seen again as before
    await h.flow.syncRoster();
    await h.settle();
    assert.ok((h.api.record?.Participants ?? []).includes('Dee Evans'));
    assert.equal(h.capture.on, true, 'Dee is counted by the consent read just before');
    h.flow.stop();
});

test('each participant: a newcomer whose consent was read longer ago is not counted at a join', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    h.advance(5_000);
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.settle();
    h.advance(RECENT_CONSENT_REPLY_MS + 1_000);
    h.flow.noteAttendeeCount(3);
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, 'Dee is seen again only when she next shows');
    h.flow.stop();
});

test('each participant: the consent of somebody already counted does not vouch for them at a join', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    // Bo Chen leaves and Eli Fox, who never consents, joins between two
    // readings, so the count does not move; then Fay Gold joins and consents.
    h.advance(5_000);
    h.flow.noteAttendeeCount(3);
    await h.flow.handleChat('Fay Gold', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, "Bo's earlier reply does not count him again, so Eli Fox is still awaited");
    h.flow.stop();
});

test('each participant: after somebody leaves, an earlier consent vouches for nobody when somebody joins', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    h.advance(5_000);
    await h.flow.handleChat('Dee Evans', 'I consent'); // read before she is counted
    await h.settle();
    h.advance(5_000);
    h.flow.noteAttendeeCount(1); // somebody leaves; who is not known
    await h.settle();
    h.advance(5_000);
    h.flow.noteAttendeeCount(3); // and two join
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, 'Dee is seen again only when she next shows');
    h.flow.stop();
});

test('each participant: a recent consent counts only for its own sender', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    h.advance(5_000);
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.settle();
    h.flow.noteAttendeeCount(4); // Dee Evans and one more join
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.ok((h.api.record?.Participants ?? []).includes('Dee Evans'));
    assert.equal(h.capture.on, false, 'the second newcomer is still awaited');
    h.flow.stop();
});

test('each participant: a newcomer\'s consent vouches at the first rise of the count only', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    h.advance(5_000);
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.settle();
    h.flow.noteAttendeeCount(3); // Dee Evans is counted
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    // Dee leaves and Eli Fox, who never consents, joins between two readings;
    // then Fay Gold joins, well within the window, and consents.
    h.advance(5_000);
    h.flow.noteAttendeeCount(4);
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.handleChat('Fay Gold', 'I consent');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, "Dee's reply does not count her again, so Eli Fox is still awaited");
    h.flow.stop();
});

test('each participant: a spoken consent does not vouch for its speaker at a join', async () => {
    const h = await harness({ deployment: { ...OPT_IN_EACH, readSpokenReplies: true } });
    await boHasConsented(h);
    assert.equal(h.flow.handleSpeech('Dee Evans', 'LMA, I consent.'), 'consent');
    await h.settle();
    h.advance(5_000);
    h.flow.noteAttendeeCount(3);
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, 'a spoken reply is not counted as a sighting at a join');
    h.flow.stop();
});

test('each participant: a consent repeated after a join by somebody counted before does not vouch for them later', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    // Dee Evans joins and consents; the count rises and Bo is seen again.
    h.advance(5_000);
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.settle();
    h.flow.noteAttendeeCount(3);
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    // A later rise resets the sightings, and Bo answers the reposted notice.
    h.advance(5_000);
    h.flow.noteAttendeeCount(4); // Cy Diaz joins
    await h.flow.handleChat('Cy Diaz', 'I consent');
    await h.flow.handleChat('Bo Chen', 'I consent');
    h.flow.noteTilePresent('Dee Evans');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    // Bo leaves and Eli Fox, who never consents, joins between two readings;
    // then Fay Gold joins and consents.
    h.advance(5_000);
    h.flow.noteAttendeeCount(5);
    await h.flow.handleChat('Fay Gold', 'I consent');
    h.flow.noteTilePresent('Dee Evans');
    h.flow.noteTilePresent('Cy Diaz');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, "Bo's repeated reply does not count him again, so Eli Fox is still awaited");
    h.flow.stop();
});

test('each participant: the first consent of somebody silent from the start does not vouch for them at a join', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    h.flow.noteAttendeeCount(3); // the VP, Bo Chen and somebody who has not spoken
    noteParticipantSeen('Bo Chen');
    await h.flow.syncRoster();
    await h.flow.handleChat('Bo Chen', 'I consent');
    await h.flow.handleChat('Xan Yu', 'I consent'); // the silent seat
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true);
    // Xan Yu leaves and Eli Fox, who never consents, joins between two
    // readings; then Fay Gold joins and consents.
    h.advance(5_000);
    h.flow.noteAttendeeCount(4);
    await h.flow.handleChat('Fay Gold', 'I consent');
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, "Xan Yu's reply does not count them again, so Eli Fox is still awaited");
    h.flow.stop();
});

test('each participant: a newcomer\'s consent stands for the seat counted at the next rise within the window only', async () => {
    for (const [gap, counted] of [
        [RECENT_CONSENT_REPLY_MS - 5_000, true],
        [RECENT_CONSENT_REPLY_MS + 5_000, false],
    ] as const) {
        const h = await harness({ deployment: OPT_IN_EACH });
        await boHasConsented(h);
        // Dee Evans consents, then leaves before any reading counts her; the
        // count rises only when somebody else joins, `gap` later.
        h.advance(1_000);
        await h.flow.handleChat('Dee Evans', 'I consent');
        await h.settle();
        h.advance(gap);
        h.flow.noteAttendeeCount(3);
        h.flow.noteTilePresent('Bo Chen');
        await h.flow.syncRoster();
        await h.settle();
        assert.equal(h.capture.on, counted, `${gap} ms after the consent`);
        h.flow.stop();
    }
});

test('each participant: a newcomer who writes something else before consenting is counted at their next sighting', async () => {
    const h = await harness({ deployment: OPT_IN_EACH });
    await boHasConsented(h);
    h.advance(1_000);
    await h.flow.handleChat('Dee Evans', 'hello everyone'); // this is the first sighting
    await h.flow.handleChat('Dee Evans', 'I consent');
    await h.settle();
    h.advance(5_000);
    h.flow.noteAttendeeCount(3);
    h.flow.noteTilePresent('Bo Chen');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, false, 'her consent was not her first sighting, so it does not vouch for her');
    await h.flow.handleChat('Dee Evans', 'thanks');
    await h.flow.syncRoster();
    await h.settle();
    assert.equal(h.capture.on, true, 'counted when she next writes');
    h.flow.stop();
});

test('each participant: where the count is read every few seconds, a newcomer\'s consent counts only for that long plus a margin', async () => {
    for (const [before, counted] of [
        [3_000 + COUNT_LAG_MARGIN_MS - 1_000, true],
        [3_000 + COUNT_LAG_MARGIN_MS + 1_000, false],
    ] as const) {
        const h = await harness({ deployment: OPT_IN_EACH });
        await boHasConsented(h);
        // The handler reads the count every 3 seconds.
        for (let n = 0; n < 4; n += 1) {
            h.advance(3_000);
            h.flow.noteAttendeeCount(2);
        }
        assert.equal(h.flow.creditWindowMs, 3_000 + COUNT_LAG_MARGIN_MS);
        await h.flow.handleChat('Dee Evans', 'I consent');
        await h.settle();
        // Readings go on at the same pace until the count rises, `before` after her reply.
        for (let waited = 3_000; waited < before; waited += 3_000) {
            h.advance(3_000);
            h.flow.noteAttendeeCount(2);
        }
        h.advance(before - Math.floor((before - 1) / 3_000) * 3_000);
        h.flow.noteAttendeeCount(3);
        h.flow.noteTilePresent('Bo Chen');
        await h.flow.syncRoster();
        await h.settle();
        assert.equal(h.capture.on, counted, `${before} ms after the consent`);
        h.flow.stop();
    }
});
