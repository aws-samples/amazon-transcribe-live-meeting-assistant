/* eslint-disable @typescript-eslint/no-explicit-any */
import { sdkChatMeta } from './meeting-consent.js';
import { Page, ConsoleMessage } from 'playwright-core';
import { CommunicationIdentityClient } from '@azure/communication-identity';
import { details, matchesEndCommand, matchesChatCommand, exitMessagesFor, ExitInfo, MeetingInitOptions } from './details.js';
import { recordTranscriptionPause } from './transcription-pause.js';
import { transcriptionService } from './scribe.js';
import { voiceAssistant } from './voice-assistant.js';
import { applyAssistantChatCommand, parseAssistantChatCommand } from './assistant-toggles.js';
import { chatHelpMessages } from './chat-help.js';
import { attachMeetingConsent, meetingConsent } from './consent-runtime.js';
import { parseChatQuestion, startChatAnswer } from './chat-ask.js';
import { noteSentChat } from './meeting-chat.js';
import { meetingChat } from './meeting-chat-runtime.js';
import { chatAddressing } from './chat-addressing.js';
import { agentSpeakingDetector } from './agent-speaking-detector.js';
import { simliAvatar } from './simli-avatar.js';
import { startTeamsSdkServer, TeamsSdkServerHandle } from './teams-sdk-server.js';
import { ComponentMissingError } from './deploy-time-components.js';
import { createLogger } from './logger.js';
import {
    ACS_FALLBACK_SUBCODES,
    AcsJoinRefusedError,
    AcsUnavailableError,
    acsRefusalFallsBack,
    reportTeamsJoined,
} from './teams-join-method.js';
import { FirstAttendeeWait } from './first-attendee-wait.js';

const log = createLogger('teams-sdk');

/** How often the active speaker is read from the ACS page (acs-active-speaker.ts). */
const SPEAKER_POLL_MS = 500;

/** The failure for an ACS connection string the identity client cannot read. Names no part of it. */
export const INVALID_CONNECTION_STRING_MESSAGE =
    'ACS_CONNECTION_STRING is not a valid Azure Communication Services connection string (it needs endpoint= and accesskey=)';

export function endpointFromConnectionString(connectionString: string): string {
    const match = /endpoint=([^;]+)/i.exec(connectionString);
    if (!match) throw new Error('ACS_CONNECTION_STRING is missing an endpoint= segment');
    return match[1].replace(/\/+$/, '');
}

// The invitation parser stores a numeric id + separate passcode for new-style
// invites, but keeps the full URL as meetingId for older meetup-join links, and
// the UI lets users paste a URL directly. ACS takes either a meetingId+passcode
// or a meetingLink, so classify the three shapes here.
export function resolveTeamsLocator(
    rawMeetingId: string,
    meetingPassword?: string,
): { meetingId: string; meetingLink: string } {
    const trimmed = rawMeetingId.trim();
    if (!trimmed) return { meetingId: '', meetingLink: '' };
    if (/^https?:\/\//i.test(trimmed)) {
        return { meetingId: '', meetingLink: trimmed.replace(/\s/g, '') };
    }
    const bare = trimmed.replace(/\s/g, '').replace(/\?.*$/, '');
    if (!bare) return { meetingId: '', meetingLink: '' };
    if (/^\d+$/.test(bare)) return { meetingId: bare, meetingLink: '' };
    const passcode = meetingPassword ? `?p=${encodeURIComponent(meetingPassword)}` : '';
    return { meetingId: '', meetingLink: `https://teams.microsoft.com/meet/${bare}${passcode}` };
}

export default class TeamsSdk {
    private endRequested: Promise<ExitInfo>;
    private requestEnd: (info: ExitInfo) => void = () => {};
    private ended = false;
    private server: TeamsSdkServerHandle | null = null;
    private acsUser: { communicationUserId: string } | null = null;
    private identityClient: CommunicationIdentityClient | null = null;
    private lastMeetingSpeaker: string | null = null;
    private lastMeetingSpeakerId: string | null = null;
    private lastReportedSpeaker: string | null = null;
    private detachAgentSpeaking: (() => void) | null = null;

    constructor() {
        this.endRequested = new Promise<ExitInfo>((resolve) => {
            this.requestEnd = (info: ExitInfo) => {
                if (this.ended) return;
                this.ended = true;
                resolve(info);
            };
        });
    }

    /**
     * Posts chat messages through the SDK page; true when the page took every
     * one (its __lmaSendChat answers false when the SDK refused one). Never throws.
     */
    private async sendMessages(page: Page, messages: string[]): Promise<boolean> {
        // So the meeting chat capture knows these when it reads them back.
        noteSentChat(messages);
        let all = true;
        for (const message of messages) {
            if (!message) continue;
            try {
                const taken = await page.evaluate((m: string) => (window as any).__lmaSendChat(m), message);
                if (taken === false) {
                    all = false;
                    log.warn('[teams-sdk] the SDK did not take a chat message (non-fatal)');
                }
                await new Promise((r) => setTimeout(r, 200));
            } catch (err) {
                all = false;
                log.warn('[teams-sdk] sendChat failed (non-fatal):', err);
            }
        }
        return all;
    }

    private async setupInMeetingMedia(page: Page): Promise<void> {
        const wantMic = voiceAssistant.isEnabled() || simliAvatar.isConnected();
        const wantVideo = simliAvatar.isConnected();
        try {
            await page.evaluate((m: boolean) => (window as any).__lmaSetMuted(m), !wantMic);
            log.info(`[teams-sdk] microphone ${wantMic ? 'unmuted (voice assistant / avatar audio)' : 'muted (no voice assistant)'}`);
        } catch (err) {
            log.warn('[teams-sdk] mute/unmute failed:', err);
        }
        if (!wantVideo) return;
        for (let attempt = 1; attempt <= 3; attempt += 1) {
            const ok = await page
                .evaluate(() => (window as any).__lmaStartCamera())
                .catch(() => false);
            if (ok) {
                const diag = await page.evaluate(() => (window as any).__lmaCameraDiag).catch(() => null);
                log.info(
                    `[teams-sdk] started video (avatar camera) attempt ${attempt} ${diag ? JSON.stringify(diag) : ''}`,
                );
                this.startVideoSendMonitor(page);
                return;
            }
            await new Promise((r) => setTimeout(r, 2000));
        }
        log.warn('[teams-sdk] failed to start avatar camera after 3 attempts');
    }

    // Frames actually leaving the container is the only proof other attendees
    // see the avatar; a published-but-empty track renders as a blank tile.
    private startVideoSendMonitor(page: Page): void {
        let reports = 0;
        const timer = setInterval(async () => {
            if (this.ended || page.isClosed() || reports >= 3) {
                clearInterval(timer);
                return;
            }
            reports += 1;
            const stats = await page.evaluate(() => (window as any).__lmaVideoSendStats()).catch(() => null);
            if (!stats) return;
            const sent = (stats.outboundVideo || []).reduce(
                (n: number, r: any) => n + (r.framesSent || r.framesEncoded || 0),
                0,
            );
            log.info(`[teams-sdk] video send stats: ${JSON.stringify(stats)}`);
            if (sent === 0) {
                log.warn(
                    '[teams-sdk] no video frames sent yet — remote participants will see a blank tile',
                );
            }
        }, 10_000);
    }

    // Speaker attribution combines two signals: ACS dominant-speaker events
    // (who the meeting says is talking) and AgentSpeakingDetector (whether the
    // voice agent / avatar is talking, measured on agent_output.monitor).
    // Without the second signal the agent's speech keeps the last human's
    // label. Mirrors the DOM Teams path.
    private async reportSpeaker(speaker: string | null, platformId: string | null = null): Promise<void> {
        // Told apart by name and id: two participants may share a name.
        const key = speaker ? `${speaker}\u0000${platformId ?? ''}` : null;
        if (!speaker || key === this.lastReportedSpeaker) return;
        this.lastReportedSpeaker = key;
        await transcriptionService.speakerChange(speaker, platformId).catch(() => {});
    }

    private startAgentSpeakingAttribution(): void {
        if (!voiceAssistant.isEnabled()) return;
        const onAgentStart = () => {
            this.reportSpeaker(details.scribeIdentity).catch(() => {});
        };
        const onAgentStop = () => {
            this.reportSpeaker(this.lastMeetingSpeaker, this.lastMeetingSpeakerId).catch(() => {});
        };
        agentSpeakingDetector.on('started', onAgentStart);
        agentSpeakingDetector.on('stopped', onAgentStop);
        if (agentSpeakingDetector.isSpeaking()) onAgentStart();
        this.detachAgentSpeaking = () => {
            agentSpeakingDetector.off('started', onAgentStart);
            agentSpeakingDetector.off('stopped', onAgentStop);
        };
    }

    /**
     * Leave the call, for a VP stopped from LMA while it is still in the
     * meeting (index.ts). Shares leaveCall's once-only guard, so the leave
     * this handler makes on its own way out is not repeated.
     */
    public async leaveMeeting(page: Page): Promise<boolean> {
        return this.leaveCall(page);
    }

    private leftCall = false;

    /** The outcome of the one leave this handler makes; asked again, it answers the same. */
    private leaveOutcome: boolean | null = null;

    /**
     * Leaves the call once. True when the leave was made and completed in time;
     * a later call (the teardown after this handler's own exit left) answers the
     * first call's outcome, so a leave that happened is not reported as not left.
     */
    private async leaveCall(page: Page): Promise<boolean> {
        if (this.leftCall) return this.leaveOutcome ?? false;
        if (page.isClosed()) return false;
        this.leftCall = true;
        try {
            const result = await Promise.race([
                page.evaluate(() => (typeof (window as any).__lmaLeave === 'function' ? (window as any).__lmaLeave() : 'no-leave-function')),
                new Promise((r) => setTimeout(() => r('leave-timeout'), 8000)),
            ]);
            log.info(`[teams-sdk] left call (${result})`);
            // Only the page's own 'disconnected' is a completed leave: it also answers
            // 'no-adapter', and 'timeout' when the call never reached Disconnected.
            this.leaveOutcome = result === 'disconnected';
        } catch (err) {
            log.warn('[teams-sdk] leave failed (session may linger in the roster):', err);
            this.leaveOutcome = false;
        }
        return this.leaveOutcome;
    }

    private startCameraWatchdog(page: Page): void {
        if (!simliAvatar.isSimliEnabled()) return;
        let consecutiveOff = 0;
        const timer = setInterval(async () => {
            if (this.ended || page.isClosed()) {
                clearInterval(timer);
                return;
            }
            if (!simliAvatar.isConnected()) return;
            const on = await page.evaluate(() => (window as any).__lmaCameraOn()).catch(() => true);
            if (!on) {
                consecutiveOff += 1;
                if (consecutiveOff >= 2) {
                    log.warn('[teams-sdk] camera OFF (x2) with avatar connected — re-starting video');
                    await page.evaluate(() => (window as any).__lmaStartCamera()).catch(() => {});
                    consecutiveOff = 0;
                }
            } else {
                consecutiveOff = 0;
            }
        }, 10_000);
    }

    public async initialize(page: Page, opts: MeetingInitOptions = {}): Promise<ExitInfo> {
        const prepareAvatar = opts.prepareAvatar ?? (async () => {});

        // Every listener this join puts on the shared page is taken off again
        // in the finally below: when Teams refuses the ACS join, the browser
        // join runs next on the same page (index.ts), and these would
        // otherwise keep logging its traffic as [teams-sdk] and route a
        // renderer crash to this finished join.
        const listeners: Array<[string, (...args: any[]) => void]> = [];
        const listen = (event: string, handler: (...args: any[]) => void): void => {
            page.on(event as any, handler);
            listeners.push([event, handler]);
        };

        listen('console', (message: ConsoleMessage) => {
            const text = message.text();
            if (text.includes('[LMA-TeamsSDK][debug]')) {
                log.debug(`TeamsSDK page: ${text}`);
            } else if (text.includes('[LMA-TeamsSDK]')) {
                log.info(`TeamsSDK page: ${text}`);
            } else if (message.type() === 'error' || message.type() === 'warning') {
                log.info(`TeamsSDK page ${message.type()}: ${text.slice(0, 500)}`);
            }
        });
        // Response bodies can carry tokens/identity material, so the body dump
        // is opt-in; the join-rejection reasons we need are mapped in-page.
        const logErrorBodies = (process.env.TEAMS_SDK_DEBUG_HTTP || '').toLowerCase() === 'true';
        listen('response', (response: any) => {
            const status = response.status();
            if (status >= 400) {
                log.info(`[teams-sdk] HTTP ${status} ← ${response.url().slice(0, 300)}`);
                if (logErrorBodies) {
                    response
                        .text()
                        .then((body: string) => {
                            if (body) log.info(`[teams-sdk] HTTP ${status} body: ${body.slice(0, 600)}`);
                        })
                        .catch(() => {});
                }
            }
        });
        listen('requestfailed', (request: any) => {
            log.warn(
                `[teams-sdk] request FAILED (${request.failure()?.errorText ?? 'unknown'}) ← ${request.url().slice(0, 300)}`,
            );
        });
        listen('pageerror', (error: unknown) => log.warn('[teams-sdk] page error:', error));
        listen('crash', () => {
            log.error('[teams-sdk] page crashed (renderer crash) — ending meeting');
            this.requestEnd({ reason: 'page-closed', trigger: 'renderer-crash' });
        });

        const substep = async (message: string): Promise<void> => {
            if (!details.invite.virtualParticipantId) return;
            try {
                const { createStatusManager } = await import('./status-manager.js');
                await createStatusManager(details.invite.virtualParticipantId).setJoiningSubstep(message);
            } catch { /* noop */ }
        };

        const connectionString = (process.env.ACS_CONNECTION_STRING || '').trim();
        if (!connectionString) {
            throw new Error('Teams SDK method selected but ACS_CONNECTION_STRING is not set');
        }
        const endpoint = endpointFromConnectionString(connectionString);
        const { meetingId, meetingLink } = resolveTeamsLocator(
            details.invite.meetingId || '',
            details.invite.meetingPassword,
        );
        if (!meetingId && !meetingLink) {
            throw new Error('meeting not found: meeting ID is empty');
        }
        // Redact the query string: the passcode rides in ?p= and this goes to CloudWatch.
        if (meetingLink) log.info(`[teams-sdk] joining via meeting link ${meetingLink.split('?')[0]}`);

        await substep('Authorizing with Azure Communication Services…');
        // The client's own error for a string it cannot read repeats the
        // string, so it is replaced with a fixed message.
        let identityClient: CommunicationIdentityClient;
        try {
            identityClient = new CommunicationIdentityClient(connectionString);
        } catch (error) {
            // Only the error's name: its message would repeat the string.
            log.warn(`[teams-sdk] the ACS client could not read the connection string (${(error as Error)?.name ?? 'unknown error'})`);
            throw new Error(INVALID_CONNECTION_STRING_MESSAGE);
        }
        // Scope the token to this meeting instead of the 24h default (ACS allows
        // 60..1440 minutes), and delete the identity on exit so tokens can't
        // outlive the meeting and identities don't accumulate on the resource.
        const tokenMinutes = Math.min(1440, Math.max(60, Math.ceil(details.meetingTimeout / 60_000) + 30));
        // A refusal here is the ACS resource's, not the meeting's (measured: a
        // 401 "Denied by the resource provider." from an Azure resource that
        // stopped accepting its access key), so the browser join can still
        // join; index.ts decides whether it does.
        let issued: Awaited<ReturnType<CommunicationIdentityClient['createUserAndToken']>>;
        try {
            issued = await identityClient.createUserAndToken(['voip', 'chat'], {
                tokenExpiresInMinutes: tokenMinutes,
            });
        } catch (err) {
            const e = err as { statusCode?: number; code?: string; message?: string };
            const status = [e.statusCode, e.code].filter((part) => part !== undefined && part !== '').join(' ');
            // Before the try whose finally takes the listeners off, so they
            // come off here: the browser join may run next on this page.
            for (const [event, handler] of listeners) page.off(event as any, handler);
            throw new AcsUnavailableError('identity', `${status ? `${status}: ` : ''}${e.message || String(err)}`);
        }
        const { user, token } = issued;
        this.acsUser = user;
        this.identityClient = identityClient;

        await prepareAvatar();

        try {
            this.server = await startTeamsSdkServer();
        } catch (err) {
            for (const [event, handler] of listeners) page.off(event as any, handler);
            // The SDK files are added to EC2 and FARGATE images at deployment; an
            // image without them joins with the browser instead.
            if (err instanceof ComponentMissingError) throw new AcsUnavailableError('setup', err.message);
            throw err;
        }
        try {
            // An init script stays on the page for every later document, so it
            // hands the configuration (an ACS token among it) only to the
            // embed server's own origin, and not to the Teams web client the
            // browser join loads into this page when it takes over.
            await page.addInitScript(
                (cfg: any) => {
                    if (window.location.origin !== cfg.origin) return;
                    (window as any).__lmaTeamsConfig = cfg;
                },
                {
                    origin: this.server.origin,
                    token,
                    endpoint,
                    acsUserId: user.communicationUserId,
                    displayName: details.scribeIdentity,
                    meetingId,
                    meetingLink,
                    passcode: details.invite.meetingPassword || '',
                    wantMic: voiceAssistant.isEnabled() || simliAvatar.isConnected(),
                },
            );
            await substep('Loading Teams meeting client…');
            // Nothing has been asked of Teams until __lmaTeamsJoin below, so a
            // client that does not load is ACS being unavailable, which the
            // browser join can still take over from.
            try {
                await page.goto(`${this.server.origin}/`, { waitUntil: 'domcontentloaded' });
                await page.waitForFunction(
                    () => (window as any).__lmaSdkReady === true || (window as any).__lmaJoinError !== null,
                    undefined,
                    { timeout: 60_000 },
                );
            } catch (err) {
                // A closed page is the VP's browser ending, not ACS: the
                // browser join could not run on it either, so no fallback.
                if (page.isClosed()) throw err;
                throw new AcsUnavailableError('setup', `the meeting client did not load (${(err as Error).message})`);
            }
            const initError = await page.evaluate(() => (window as any).__lmaJoinError).catch(() => null);
            if (initError) {
                if (initError.detail) log.error(`[teams-sdk] init error detail: ${initError.detail}`);
                throw new AcsUnavailableError('setup', initError.reason || 'unknown');
            }

            await substep('Joining the meeting…');
            await page.evaluate(() => (window as any).__lmaTeamsJoin());

            const joinDeadline = Date.now() + details.waitingTimeout;
            let joined = false;
            let lobbyAnnounced = false;
            while (Date.now() < joinDeadline) {
                if (page.isClosed()) break;
                const state = await page
                    .evaluate(() => ({
                        call: (window as any).__lmaCallState(),
                        error: (window as any).__lmaJoinError,
                        endReason: (window as any).__lmaCallEndReason,
                    }))
                    .catch(() => null);
                if (!state) break;
                if (state.error) {
                    // A refusal the browser join may take over from (the
                    // meeting's tenant or meeting type deciding) is thrown as
                    // its own type; index.ts decides whether to fall back.
                    if (acsRefusalFallsBack({ subCode: state.error.subCode })) {
                        throw new AcsJoinRefusedError(state.error.subCode, state.error.reason || 'join refused');
                    }
                    throw new Error(`Teams SDK join failed: ${state.error.reason || 'join failed'}`);
                }
                if (state.call.page === 'accessDeniedTeamsMeeting') {
                    // Avoid the words "password"/"passcode": index.ts classifies
                    // failure messages by substring and would report this as
                    // "Wrong meeting password", hiding the real diagnosis.
                    // The composite shows this page for subCode 5854 only,
                    // which its own strings describe as not being granted
                    // entry to the call (declined from the lobby). Not a
                    // fallback case: see acsRefusalFallsBack.
                    throw new Error('Teams SDK join failed: access denied (Teams did not grant the participant entry to the call, for example it was declined from the lobby; subCode 5854)');
                }
                if (state.call.callState === 'InLobby' || state.call.page === 'lobby') {
                    if (!lobbyAnnounced) {
                        lobbyAnnounced = true;
                        log.info('[teams-sdk] in lobby, waiting to be admitted');
                        await substep('Waiting to be admitted from the lobby…');
                    }
                }
                if (state.endReason) {
                    log.info(`[teams-sdk] call ended before admission (code=${state.endReason.code} subCode=${state.endReason.subCode})`);
                    // The same refusals can arrive as callEnded alone (measured:
                    // 403/5723 about 2 s after joinCall) when the 403 body was
                    // not one the page recognised.
                    if (acsRefusalFallsBack({ subCode: state.endReason.subCode })) {
                        const subCode = state.endReason.subCode as number;
                        throw new AcsJoinRefusedError(
                            subCode,
                            `Teams ended the call before admission (code=${state.endReason.code} subCode=${subCode}): ${ACS_FALLBACK_SUBCODES[subCode]}`,
                        );
                    }
                    return { reason: 'never-joined', trigger: 'acs-not-admitted' };
                }
                if (state.call.callState === 'Connected' && state.call.page === 'call') {
                    joined = true;
                    break;
                }
                await new Promise((r) => setTimeout(r, 1000));
            }

            if (!joined) {
                log.info('[teams-sdk] never admitted before waitingTimeout');
                return { reason: 'never-joined', trigger: 'acs-not-admitted' };
            }
            log.info('[teams-sdk] joined meeting');
            await reportTeamsJoined('acs');

            await substep('Setting up audio and video…');
            await this.setupInMeetingMedia(page);
            this.startCameraWatchdog(page);
            this.startAgentSpeakingAttribution();

            await substep('In the meeting — posting introduction…');
            await this.sendMessages(page, details.introMessages);
            // The meeting consent flow, when the meeting runs one
            // (meeting-consent.ts). The call's own participant list is the
            // roster; the page is LMA's own, so one screenshot is all there is.
            attachMeetingConsent(page, {
                send: (messages) => this.sendMessages(page, messages),
                readRoster: () => page.evaluate(() => (window as any).__lmaParticipantNames?.() ?? null).catch(() => null),
                leave: (objector) => {
                    details.start = false;
                    this.requestEnd({ reason: 'consent-objection', trigger: 'consent-objection', requestedBy: objector });
                },
            });
            if (details.start) {
                log.info(details.startMessages[0]);
                await this.sendMessages(page, details.startMessages);
                transcriptionService.startTranscription();
            }

            // Who is talking, read on its own short timer: the meeting page
            // names a row by the speaker reported during its speech, so a
            // change seen only on the 3 s monitor tick arrives late, and a short
            // turn between two ticks not at all (acs-active-speaker.ts).
            let lastSpeaker = '';
            let speakerPollBusy = false;
            const speakerTimer = setInterval(async () => {
                if (speakerPollBusy || this.ended || page.isClosed()) return;
                speakerPollBusy = true;
                try {
                    const pick = await page
                        .evaluate(() => (window as any).__lmaPickSpeaker?.() ?? null)
                        .catch(() => null);
                    if (!pick || !pick.speaker) return;
                    const speakerKey = `${pick.speaker}\u0000${pick.speakerId}`;
                    if (speakerKey === lastSpeaker) return;
                    lastSpeaker = speakerKey;
                    if (pick.speaker === details.scribeIdentity || pick.speaker === details.scribeName) return;
                    this.lastMeetingSpeaker = pick.speaker;
                    this.lastMeetingSpeakerId = pick.speakerId || null;
                    // Don't overwrite the agent's label mid-utterance; the
                    // detector's 'stopped' handler restores this speaker.
                    if (!agentSpeakingDetector.isSpeaking()) {
                        await this.reportSpeaker(pick.speaker, this.lastMeetingSpeakerId);
                    }
                } finally {
                    speakerPollBusy = false;
                }
            }, SPEAKER_POLL_MS);
            let consecutiveLonely = 0;
            const POLLS_BEFORE_LONELY = 2;
            // Until somebody else has been counted, a lonely count does not end the
            // meeting before the first-attendee wait is over (first-attendee-wait.ts).
            const firstAttendee = new FirstAttendeeWait();
            let firstAttendeeWaitReported = false;
            let pollsSinceLonelyCheck = 0;
            const monitorTimer = setInterval(async () => {
                if (this.ended || page.isClosed()) return;
                let snap: {
                    chats: Array<{ senderName: string; senderId?: string | null; text: string; id?: string | null; time?: string | null; links?: string[] }>;
                    count: number;
                    call: { page: string; callState: string };
                    endReason: { code?: number; subCode?: number } | null;
                } | null;
                try {
                    snap = await page.evaluate(() => {
                        const w = window as any;
                        const chats = w.__lmaChatQueue.splice(0, w.__lmaChatQueue.length);
                        return {
                            chats,
                            count: w.__lmaParticipantCount(),
                            call: w.__lmaCallState(),
                            endReason: w.__lmaCallEndReason,
                        };
                    });
                } catch {
                    return;
                }
                if (!snap) return;

                if (snap.call.callState === 'Disconnected' || snap.endReason) {
                    const removed = snap.call.page === 'removedFromCall';
                    const codes = snap.endReason
                        ? `code=${snap.endReason.code} subCode=${snap.endReason.subCode}`
                        : 'no endReason';
                    log.info(`[teams-sdk] call ended (page=${snap.call.page} ${codes})`);
                    this.requestEnd({
                        reason: removed ? 'removed-from-meeting' : 'host-ended',
                        // The platform's codes go after a colon so that
                        // normalizeExitTrigger slugs them: the prefix is one of
                        // two fixed values and the codes are the detail, which
                        // is what lets rows be counted by prefix.
                        trigger: `ACS_${removed ? 'REMOVED' : 'DISCONNECTED'}:${codes}`,
                    });
                    return;
                }

                if (snap.count >= 1) meetingConsent.noteAttendeeCount(snap.count);

                for (const chat of snap.chats) {
                    const sender = chat.senderName || null;
                    const rawBody = chat.text || '';
                    // Which LMA VP the message is for, when there are several
                    // (chat-addressing.ts). One for another VP, or the bare
                    // "LMA" with several here, is meeting chat only.
                    // A Teams meeting chat has no private messages.
                    const route = chatAddressing.route(rawBody, sender, 'everyone');
                    if (!route.act) {
                        meetingChat.offer({
                            platform: 'teams-sdk',
                            text: rawBody,
                            commandText: route.text,
                            sender,
                            id: chat.id ?? null,
                            platformTime: chat.time ?? null,
                            audience: 'everyone',
                            links: chat.links,
                        });
                        continue;
                    }
                    // Read with its address reduced to "LMA".
                    const body = route.text;
                    // A consent reply, or "LMA start" while consent is withheld.
                    if (await meetingConsent.handleChat(sender, body, chat.senderId ?? null, sdkChatMeta(chat.id, chat.time, chat))) continue;
                    if (matchesEndCommand(body)) {
                        log.info(`[teams-sdk] asked to leave by ${sender || 'a participant'} (message of ${String(body ?? '').length} characters)`);
                        await this.sendMessages(page, exitMessagesFor(sender));
                        details.start = false;
                        this.requestEnd({ reason: 'end-command', trigger: 'chat', requestedBy: sender, matchedMessage: body });
                        return;
                    }
                    // Checked ahead of pause/resume so an assistant-mode toggle
                    // lands whether or not transcription is paused; the two
                    // vocabularies are disjoint.
                    const assistantToggle = parseAssistantChatCommand(body);
                    // Answered in the background, so the next poll is not held up.
                    const chatQuestion = assistantToggle ? null : parseChatQuestion(body);
                    // Not a branch of the chain below, so the question is still
                    // recorded as meeting chat.
                    if (chatQuestion) {
                        void startChatAnswer(chatQuestion, sender, 'teams-sdk', async (messages, answered) => {
                            await this.sendMessages(page, messages);
                            // The meeting assistant's answer, not a notice, is added to the
                            // transcript when the question was (meeting-chat.ts).
                            if (answered) {
                                meetingChat.offerAnswer(
                                    { platform: 'teams-sdk', text: rawBody, sender, id: chat.id ?? null },
                                    messages,
                                );
                            }
                        });
                    }
                    if (assistantToggle) {
                        await this.sendMessages(
                            page,
                            await applyAssistantChatCommand(voiceAssistant, assistantToggle, sender),
                        );
                    } else if (matchesChatCommand(body, details.helpCommand)) {
                        // Answered whether or not transcription is paused: the list is how
                        // someone finds out how to resume it.
                        log.info('[chat-help] posting the chat command list');
                        await this.sendMessages(page, chatHelpMessages(voiceAssistant));
                    } else if (details.start && matchesChatCommand(body, details.pauseCommand)) {
                        details.start = false;
                        void recordTranscriptionPause(true, sender);
                        log.info(details.pauseMessages[0]);
                        await this.sendMessages(page, details.pauseMessages);
                    } else if (!details.start && matchesChatCommand(body, details.startCommand)) {
                        details.start = true;
                        void recordTranscriptionPause(false, null);
                        log.info(details.startMessages[0]);
                        await this.sendMessages(page, details.startMessages);
                        transcriptionService.startTranscription();
                    } else {
                        // Meeting chat, for the transcript (meeting-chat.ts decides).
                        meetingChat.offer({
                            platform: 'teams-sdk',
                            text: rawBody,
                            commandText: body,
                            sender,
                            id: chat.id ?? null,
                            platformTime: chat.time ?? null,
                            // A Teams meeting chat is one thread everyone in the meeting reads.
                            audience: 'everyone',
                            links: chat.links,
                        });
                    }
                }

                pollsSinceLonelyCheck += 1;
                if (pollsSinceLonelyCheck >= 10) {
                    pollsSinceLonelyCheck = 0;
                    // The call's participant list decides which other LMA VPs
                    // are here (chat-addressing.ts).
                    chatAddressing.noteRoster(
                        await page
                            .evaluate(() => (window as any).__lmaParticipantNames?.() ?? null)
                            .catch(() => null),
                    );
                    firstAttendee.note(snap.count);
                    if (snap.count >= 0 && snap.count <= 1) {
                        consecutiveLonely += 1;
                        if (consecutiveLonely >= POLLS_BEFORE_LONELY && !firstAttendee.mayLeaveAlone()) {
                            if (!firstAttendeeWaitReported) {
                                firstAttendeeWaitReported = true;
                                log.info(`[teams-sdk] nobody else has joined yet (count=${snap.count}) — waiting up to ${Math.round(firstAttendee.remainingMs() / 1000)} s more for the first attendee`);
                            }
                        } else if (consecutiveLonely >= POLLS_BEFORE_LONELY) {
                            log.info(`[teams-sdk] alone in meeting (count=${snap.count}) — leaving`);
                            details.start = false;
                            this.requestEnd({ reason: 'alone-in-meeting', trigger: 'acs-participants' });
                        }
                    } else {
                        consecutiveLonely = 0;
                    }
                }
            }, 3000);

            log.info('Waiting for meeting end.');
            const timeoutPromise = new Promise<ExitInfo>((resolve) =>
                setTimeout(() => resolve({ reason: 'meeting-timeout', trigger: 'meetingTimeout' }), details.meetingTimeout),
            );
            const exitInfo = await Promise.race([this.endRequested, timeoutPromise]);
            clearInterval(monitorTimer);
            clearInterval(speakerTimer);
            details.start = false;

            log.info(`Meeting ended (reason=${exitInfo.reason} trigger=${exitInfo.trigger ?? 'n/a'}).`);
            return exitInfo;
        } finally {
            // Must run on every exit path, not just a normal meeting end: the
            // lobby-timeout returns and the join throws would otherwise abandon
            // the ACS session, leaving a "Leaving..." ghost in the roster.
            this.detachAgentSpeaking?.();
            this.detachAgentSpeaking = null;
            await this.leaveCall(page);
            for (const [event, handler] of listeners) page.off(event as any, handler);
            try {
                await this.server?.close();
            } catch { /* noop */ }
            if (this.identityClient && this.acsUser) {
                try {
                    await this.identityClient.deleteUser(this.acsUser);
                    log.info('[teams-sdk] revoked ACS identity');
                } catch (err) {
                    log.warn('[teams-sdk] failed to delete ACS identity (token expires on its own):', err);
                }
            }
        }
    }
}
