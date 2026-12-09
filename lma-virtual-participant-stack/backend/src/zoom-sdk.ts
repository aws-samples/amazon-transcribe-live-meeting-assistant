/* eslint-disable @typescript-eslint/no-explicit-any */
import { sdkChatMeta } from './meeting-consent.js';
import { Page, ConsoleMessage } from 'playwright-core';
import jwt from 'jsonwebtoken';
import { details, matchesEndCommand, matchesChatCommand, exitMessagesFor, ExitInfo, MeetingInitOptions } from './details.js';
import { recordTranscriptionPause } from './transcription-pause.js';
import { transcriptionService } from './scribe.js';
import { voiceAssistant } from './voice-assistant.js';
import { applyAssistantChatCommand, parseAssistantChatCommand } from './assistant-toggles.js';
import { chatHelpMessages } from './chat-help.js';
import { attachMeetingConsent, meetingConsent } from './consent-runtime.js';
import { parseChatQuestion, startChatAnswer } from './chat-ask.js';
import { ChatAudience, noteSentChat } from './meeting-chat.js';
import { meetingChat } from './meeting-chat-runtime.js';
import { chatAddressing } from './chat-addressing.js';
import { simliAvatar } from './simli-avatar.js';
import { startZoomSdkServer, ZoomSdkServerHandle } from './zoom-sdk-server.js';
import { POSITIONAL_CLICK_TIMEOUT_MS } from './prejoin-actions.js';
import { applyZoomPersonalLink } from './zoom-join-link.js';
import { createLogger } from './logger.js';
import { FirstAttendeeWait } from './first-attendee-wait.js';
import { zoomSdkAttendeeNames } from './zoom-participants-pane.js';

const log = createLogger('zoom-sdk');

const STATUS_CONNECTED = 2;
const STATUS_DISCONNECTED = 3;

const REASON_HOST_ENDED = 1;
const REASON_KICKED = 6;

function buildSignature(clientId: string, clientSecret: string, meetingNumber: string): string {
    const iat = Math.floor(Date.now() / 1000) - 30;
    const exp = iat + 60 * 60 * 2;
    const payload = {
        appKey: clientId,
        sdkKey: clientId,
        mn: meetingNumber,
        role: 0,
        iat,
        exp,
        tokenExp: exp,
    };
    return jwt.sign(payload, clientSecret, { algorithm: 'HS256', header: { alg: 'HS256', typ: 'JWT' } });
}

/** One chat message as the in-page listener queues it (zoom-sdk-server.ts). */
export interface ZoomSdkChat {
    senderName: string;
    /** The sender's participant id, the active speaker's `userId`, when the payload gives one. */
    senderId?: string | null;
    text: string;
    id?: string | number | null;
    time?: string | number | null;
    receiverId?: string | number | null;
    receiverName?: string | null;
}

/**
 * Who a Meeting SDK chat message went to. The SDK addresses everyone as
 * receiver 0 (the id its own sendChat takes for everyone), named "Everyone";
 * any other receiver is a private message. Unknown when the payload names no
 * receiver, and the meeting chat capture does not add such a message. Not confirmed against a live payload: the capture's debug line
 * reports whether a recipient was read.
 */
export function zoomSdkChatAudience(
    receiverId: string | number | null | undefined,
    receiverName: string | null | undefined,
): ChatAudience | undefined {
    const name = (receiverName ?? '').trim();
    if (name) return /^everyone\b/i.test(name) && !/privately|direct message/i.test(name) ? 'everyone' : 'direct';
    if (receiverId === null || receiverId === undefined || String(receiverId).trim() === '') return undefined;
    return String(receiverId).trim() === '0' ? 'everyone' : 'direct';
}

export default class ZoomSdk {
    private endRequested: Promise<ExitInfo>;
    private requestEnd: (info: ExitInfo) => void = () => {};
    private ended = false;
    private server: ZoomSdkServerHandle | null = null;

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
                    log.warn('[zoom-sdk] the SDK did not take a chat message (non-fatal)');
                }
                await new Promise((r) => setTimeout(r, 200));
            } catch (err) {
                all = false;
                log.warn('[zoom-sdk] sendChat failed (non-fatal):', err);
            }
        }
        return all;
    }

    private async clickBySvg(page: Page, svgSelectors: string[], labelRe: string): Promise<boolean> {
        const handle = await page.evaluateHandle(
            (args: { svgSels: string[]; labelSrc: string }) => {
                for (const sel of args.svgSels) {
                    const svg = document.querySelector(sel);
                    if (svg) {
                        const b = svg.closest('button,[role="button"]');
                        if (b) return b;
                    }
                }
                const re = new RegExp(args.labelSrc, 'i');
                const all = document.querySelectorAll('button[aria-label],[role="button"][aria-label]');
                for (const el of Array.from(all)) {
                    if (re.test(el.getAttribute('aria-label') || '')) return el;
                }
                return null;
            },
            { svgSels: svgSelectors, labelSrc: labelRe },
        );
        const el = handle.asElement();
        if (!el) {
            await handle.dispose();
            return false;
        }
        try {
            await el.click({ force: true, timeout: POSITIONAL_CLICK_TIMEOUT_MS });
            return true;
        } catch (err) {
            log.warn('[zoom-sdk] click failed:', err);
            return false;
        } finally {
            await handle.dispose();
        }
    }

    // After joining, the SDK lands muted / video-off and sometimes with audio
    // not yet connected (a "Join Audio" prompt). Drive the in-meeting toolbar so
    // the VP actually captures meeting audio (transcription + voice assistant),
    // speaks (agent_mic), and publishes the avatar camera. Trusted Playwright
    // clicks only — synthetic in-page clicks don't satisfy the SDK's media-gesture
    // requirement (same reason the preview Join needs a real click).
    private async setupInMeetingMedia(page: Page): Promise<void> {
        const wantMic = voiceAssistant.isEnabled() || simliAvatar.isConnected();
        const wantVideo = simliAvatar.isConnected();
        const deadline = Date.now() + 20000;
        let audioDone = false;
        let micDone = false;
        let videoDone = !wantVideo;
        let videoClicks = 0;
        while (Date.now() < deadline) {
            const state = await page
                .evaluate(() => (window as any).__lmaMediaState())
                .catch(() => null);
            if (!state) {
                await new Promise((r) => setTimeout(r, 1000));
                continue;
            }

            if (!audioDone && state.needJoinAudio && !state.audioJoined) {
                if (await this.clickBySvg(page, [], 'join audio|connect audio|computer audio')) {
                    log.info('[zoom-sdk] joined computer audio');
                }
                await new Promise((r) => setTimeout(r, 1500));
                continue;
            }
            if (state.audioJoined) audioDone = true;

            if (!micDone && audioDone) {
                if (wantMic && state.muted) {
                    if (await this.clickBySvg(page, ['svg.SvgAudioUnmute'], 'unmute')) {
                        log.info('[zoom-sdk] unmuted microphone (voice assistant / avatar audio)');
                    }
                } else if (!wantMic && !state.muted) {
                    if (await this.clickBySvg(page, ['svg.SvgAudioMute'], 'mute my|^mute$')) {
                        log.info('[zoom-sdk] muted microphone (no voice assistant)');
                    }
                }
                micDone = true;
            }

            if (!videoDone && state.videoOff) {
                videoClicks += 1;
                if (await this.clickBySvg(page, ['svg.SvgVideoOff', 'svg.SvgVideoOffDisallowed'], 'start video|start my video')) {
                    log.info(`[zoom-sdk] started video (avatar camera) attempt ${videoClicks}`);
                }
                await new Promise((r) => setTimeout(r, 2000));
                if (videoClicks >= 3) videoDone = true;
                continue;
            }
            if (!state.videoOff) videoDone = true;

            // Without the avatar the camera must stay off. The SDK used to land
            // video-off because the browser had no camera; with the blank camera
            // (blank-camera.ts) listed it could start video, so stop it here.
            if (!wantVideo && state.videoOn && videoClicks < 3) {
                videoClicks += 1;
                if (await this.clickBySvg(page, ['svg.SvgVideoOn'], 'stop video|stop my video')) {
                    log.info(`[zoom-sdk] stopped video (no avatar) attempt ${videoClicks}`);
                }
                await new Promise((r) => setTimeout(r, 2000));
                continue;
            }

            if (audioDone && micDone && videoDone) {
                log.info(`[zoom-sdk] media setup complete (audio=${audioDone} mic=${micDone} video=${!wantVideo ? 'n/a' : 'on'})`);
                return;
            }
            await new Promise((r) => setTimeout(r, 1000));
        }
        log.info(`[zoom-sdk] media setup finished (audio=${audioDone} mic=${micDone} videoDone=${videoDone})`);
    }

    // Zoom can flip the camera off mid-meeting; re-start it when the avatar is
    // connected but video reads off. Mirrors zoom.ts startCameraWatchdog.
    private startCameraWatchdog(page: Page): void {
        if (!simliAvatar.isSimliEnabled()) return;
        let consecutiveOff = 0;
        const timer = setInterval(async () => {
            if (this.ended || page.isClosed()) {
                clearInterval(timer);
                return;
            }
            if (!simliAvatar.isConnected()) return;
            const state = await page.evaluate(() => (window as any).__lmaMediaState()).catch(() => null);
            if (state && state.videoOff) {
                consecutiveOff += 1;
                if (consecutiveOff >= 2) {
                    log.warn('[zoom-sdk] camera OFF (x2) with avatar connected — re-starting video');
                    await this.clickBySvg(page, ['svg.SvgVideoOff', 'svg.SvgVideoOffDisallowed'], 'start video|start my video');
                    consecutiveOff = 0;
                }
            } else {
                consecutiveOff = 0;
            }
        }, 10_000);
    }

    private leftMeeting = false;

    /** The outcome of the one leave this handler makes; asked again, it answers the same. */
    private leaveOutcome: boolean | null = null;

    /**
     * Leave the meeting through the Meeting SDK. Called on this handler's own
     * way out and for a VP stopped from LMA (index.ts); runs once. True when the
     * SDK was asked to leave (it does not report completion).
     */
    public async leaveMeeting(page: Page): Promise<boolean> {
        if (this.leftMeeting) return this.leaveOutcome ?? false;
        if (page.isClosed()) return false;
        this.leftMeeting = true;
        try {
            this.leaveOutcome = (await page.evaluate(() => (window as any).__lmaLeave())) === true;
        } catch {
            this.leaveOutcome = false;
        }
        return this.leaveOutcome;
    }

    public async initialize(page: Page, opts: MeetingInitOptions = {}): Promise<ExitInfo> {
        const prepareAvatar = opts.prepareAvatar ?? (async () => {});

        page.on('console', (message: ConsoleMessage) => {
            const text = message.text();
            if (text.includes('[LMA-ZoomSDK]')) log.info(`ZoomSDK page: ${text}`);
        });
        page.on('pageerror', (error: unknown) => log.warn('[zoom-sdk] page error:', error));
        page.on('crash', () => {
            log.error('[zoom-sdk] page crashed (renderer crash) — ending meeting');
            this.requestEnd({ reason: 'page-closed', trigger: 'renderer-crash' });
        });

        const substep = async (message: string): Promise<void> => {
            if (!details.invite.virtualParticipantId) return;
            try {
                const { createStatusManager } = await import('./status-manager.js');
                await createStatusManager(details.invite.virtualParticipantId).setJoiningSubstep(message);
            } catch { /* noop */ }
        };

        const clientId = (process.env.ZOOM_MEETING_SDK_CLIENT_ID || '').trim();
        const clientSecret = (process.env.ZOOM_MEETING_SDK_CLIENT_SECRET || '').trim();
        if (!clientId || !clientSecret) {
            throw new Error('Zoom SDK method selected but ZOOM_MEETING_SDK_CLIENT_ID / ZOOM_MEETING_SDK_CLIENT_SECRET are not set');
        }
        // A personal meeting link (/my/<name>) is resolved to its meeting
        // number first, as the web-client join does (zoom.ts).
        if (details.invite.zoomPersonalLink) {
            await substep('Looking up the personal meeting link…');
            if (!(await applyZoomPersonalLink(details.invite))) {
                return { reason: 'never-joined', trigger: 'pre-join:zoom-link-unresolved' };
            }
        }
        const meetingNumber = (details.invite.meetingId || '').replace(/\D/g, '');
        if (!meetingNumber) {
            throw new Error('meeting not found: meeting ID is empty or non-numeric');
        }
        await substep('Authorizing with Zoom SDK…');
        const signature = buildSignature(clientId, clientSecret, meetingNumber);

        await prepareAvatar();

        this.server = await startZoomSdkServer();
        await page.addInitScript(
            (cfg: any) => {
                (window as any).__lmaZoomConfig = cfg;
            },
            {
                meetingNumber,
                signature,
                // Passed as given, including a password that is the pwd value
                // of a Zoom join link (meeting-password.ts zoomPasswordKind).
                // The web-client join puts such a value on the join URL; for
                // the Meeting SDK it has not been tested whether `passWord`
                // takes it in place of the passcode.
                passWord: details.invite.meetingPassword || '',
                userName: details.scribeIdentity,
                leaveUrl: `${this.server.origin}/left.html`,
            },
        );
        await substep('Loading Zoom SDK…');
        await page.goto(`${this.server.origin}/`, { waitUntil: 'domcontentloaded' });

        await page.waitForFunction(() => (window as any).__lmaSdkReady === true, undefined, { timeout: 60_000 });

        const isolated = await page.evaluate(() => (window as any).crossOriginIsolated === true).catch(() => false);
        if (!isolated) {
            log.warn('[zoom-sdk] crossOriginIsolated=false — gallery/SAB view may be degraded');
        }

        await substep('Joining the meeting…');
        await page.evaluate(() => (window as any).__lmaZoomJoin());

        const joinDeadline = Date.now() + details.waitingTimeout;
        let joined = false;
        let previewClicked = false;
        while (Date.now() < joinDeadline) {
            if (page.isClosed()) break;

            if (!previewClicked) {
                const btn = await page.$('button.preview-join-button');
                if (btn) {
                    try {
                        await btn.click({ timeout: POSITIONAL_CLICK_TIMEOUT_MS });
                        previewClicked = true;
                        log.info('[zoom-sdk] clicked preview Join');
                    } catch (err) {
                        log.warn('[zoom-sdk] preview Join click failed (will retry):', err);
                    }
                }
            }

            const state = await page
                .evaluate(() => ({
                    status: (window as any).__lmaMeetingStatus,
                    error: (window as any).__lmaJoinError,
                    waiting: (window as any).__lmaInWaitingRoom,
                    previewActive: typeof (window as any).__lmaPreviewActive === 'function' ? (window as any).__lmaPreviewActive() : false,
                }))
                .catch(() => null);
            if (!state) break;
            if (state.error) {
                const reason = String(state.error.reason || 'join failed');
                throw new Error(`Zoom SDK join failed (code=${state.error.errorCode}): ${reason}`);
            }
            if (state.status === STATUS_CONNECTED && !state.waiting && !state.previewActive) {
                joined = true;
                break;
            }
            await new Promise((r) => setTimeout(r, 1000));
        }

        if (!joined) {
            log.info('[zoom-sdk] never admitted before waitingTimeout');
            return { reason: 'never-joined', trigger: 'sdk-not-admitted' };
        }
        log.info('[zoom-sdk] joined meeting');

        await page.evaluate(() => (window as any).__lmaStartPopupDismiss()).catch(() => {});

        await substep('Setting up audio and video…');
        await this.setupInMeetingMedia(page);
        this.startCameraWatchdog(page);

        await substep('In the meeting — posting introduction…');
        await this.sendMessages(page, details.introMessages);
        // The meeting consent flow, when the meeting runs one (meeting-consent.ts).
        // The page is LMA's own embed of the Meeting SDK, so one screenshot of it.
        let sdkAttendeesMissingLogged = false;
        attachMeetingConsent(page, {
            send: (messages) => this.sendMessages(page, messages),
            // The SDK's own attendee list, names and all; null (the count and
            // the names seen) when it gives none (zoom-participants-pane.ts).
            readRoster: async () => {
                if (this.ended || page.isClosed()) return null;
                const read = await page
                    .evaluate(async () => {
                        const w = window as any;
                        if (typeof w.__lmaAttendees !== 'function') return null;
                        return { list: await w.__lmaAttendees(), self: w.__lmaSelfId?.() ?? null };
                    })
                    .catch(() => null);
                const names = read ? zoomSdkAttendeeNames(read.list, read.self, [details.scribeIdentity, details.lmaIdentity, details.scribeName]) : null;
                if (names === null && !sdkAttendeesMissingLogged) {
                    sdkAttendeesMissingLogged = true;
                    log.info('[zoom-sdk] the Meeting SDK gave no attendee list; the participant list falls back to the attendee count and the names seen.');
                }
                return names;
            },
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

        let lastSpeaker = '';
        let consecutiveLonely = 0;
        const POLLS_BEFORE_LONELY = 2;
        // Until somebody else has been counted, a lonely count does not end the
        // meeting before the first-attendee wait is over (first-attendee-wait.ts).
        const firstAttendee = new FirstAttendeeWait();
        let firstAttendeeWaitReported = false;
        let pollsSinceLonelyCheck = 0;
        const monitorTimer = setInterval(async () => {
            if (this.ended || page.isClosed()) return;
            let snap: { speaker: string; speakerId: string; chats: ZoomSdkChat[]; count: number; domCount: number; status: number; selfLeave: number | null } | null;
            try {
                snap = await page.evaluate(() => {
                    const w = window as any;
                    const chats = w.__lmaChatQueue.splice(0, w.__lmaChatQueue.length);
                    return {
                        speaker: w.__lmaActiveSpeaker || '',
                        speakerId: w.__lmaActiveSpeakerId || '',
                        chats,
                        count: w.__lmaParticipantCount,
                        domCount: typeof w.__lmaParticipantCountDom === 'function' ? w.__lmaParticipantCountDom() : -1,
                        status: w.__lmaMeetingStatus,
                        selfLeave: w.__lmaSelfLeaveReason,
                    };
                });
            } catch {
                return;
            }
            if (!snap) return;

            if (snap.status === STATUS_DISCONNECTED) {
                const removed = snap.selfLeave === REASON_KICKED;
                const hostEnded = snap.selfLeave === REASON_HOST_ENDED;
                this.requestEnd({
                    reason: removed ? 'removed-from-meeting' : 'host-ended',
                    trigger: hostEnded ? 'SDK_HOST_ENDED' : removed ? 'SDK_REMOVED' : 'SDK_DISCONNECTED',
                });
                return;
            }

            // Told apart by name and id: two participants may share a name.
            const speakerKey = `${snap.speaker}\u0000${snap.speakerId}`;
            if (snap.speaker && speakerKey !== lastSpeaker) {
                lastSpeaker = speakerKey;
                if (snap.speaker !== details.scribeIdentity && snap.speaker !== details.scribeName) {
                    await transcriptionService.speakerChange(snap.speaker, snap.speakerId || null).catch(() => {});
                } else {
                    // Not a participant, but the attendee before is no longer shown.
                    try {
                        transcriptionService.noteOwnIdentityShown();
                    } catch {
                        /* attribution must never break the meeting loop */
                    }
                }
            }

            // The same count the alone-in-meeting check below prefers.
            const consentCount = snap.domCount >= 0 ? snap.domCount : snap.count;
            if (consentCount >= 1) meetingConsent.noteAttendeeCount(consentCount);

            for (const chat of snap.chats) {
                const sender = chat.senderName || null;
                const rawBody = chat.text || '';
                const chatId = chat.id == null ? null : String(chat.id);
                const audience = zoomSdkChatAudience(chat.receiverId, chat.receiverName);
                // Which LMA VP the message is for, when there are several
                // (chat-addressing.ts). One for another VP, or the bare "LMA"
                // with several here, is meeting chat only. A private message,
                // or one whose payload names no receiver, is not acted on at all.
                const route = chatAddressing.route(rawBody, sender, audience);
                if (!route.act) {
                    meetingChat.offer({
                        platform: 'zoom-sdk',
                        text: rawBody,
                        commandText: route.text,
                        sender,
                        id: chatId,
                        platformTime: chat.time ?? null,
                        audience,
                    });
                    continue;
                }
                // Read with its address reduced to "LMA".
                const body = route.text;
                // A consent reply, or "LMA start" while consent is withheld.
                if (await meetingConsent.handleChat(sender, body, chat.senderId ?? null, sdkChatMeta(chatId, chat.time, chat))) continue;
                if (matchesEndCommand(body)) {
                    log.info(`[zoom-sdk] asked to leave by ${sender || 'a participant'} (message of ${String(body ?? '').length} characters)`);
                    await this.sendMessages(page, exitMessagesFor(sender));
                    details.start = false;
                    this.requestEnd({ reason: 'end-command', trigger: 'chat', requestedBy: sender, matchedMessage: body });
                    return;
                }
                // Checked ahead of pause/resume so an assistant-mode toggle lands
                // whether or not transcription is paused; the two vocabularies
                // are disjoint.
                const assistantToggle = parseAssistantChatCommand(body);
                // Answered in the background, so the next poll is not held up.
                const chatQuestion = assistantToggle ? null : parseChatQuestion(body);
                // Not a branch of the chain below, so the question is still
                // recorded as meeting chat.
                if (chatQuestion) {
                    void startChatAnswer(chatQuestion, sender, 'zoom-sdk', async (messages, answered) => {
                        await this.sendMessages(page, messages);
                        // The meeting assistant's answer, not a notice, is added to the
                        // transcript when the question was (meeting-chat.ts).
                        if (answered) {
                            meetingChat.offerAnswer(
                                { platform: 'zoom-sdk', text: rawBody, sender, id: chatId },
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
                        platform: 'zoom-sdk',
                        text: rawBody,
                        commandText: body,
                        sender,
                        id: chatId,
                        platformTime: chat.time ?? null,
                        audience,
                    });
                }
            }

            pollsSinceLonelyCheck += 1;
            if (pollsSinceLonelyCheck >= 10) {
                pollsSinceLonelyCheck = 0;
                // Prefer the in-meeting toolbar counter (authoritative); fall
                // back to the event-accumulated count only when the DOM counter
                // is absent (domCount === -1), so a missed onUserJoin can't
                // falsely strand the VP as "alone".
                const effectiveCount = snap.domCount >= 0 ? snap.domCount : snap.count;
                firstAttendee.note(effectiveCount);
                if (effectiveCount <= 1) {
                    consecutiveLonely += 1;
                    if (consecutiveLonely >= POLLS_BEFORE_LONELY && !firstAttendee.mayLeaveAlone()) {
                        if (!firstAttendeeWaitReported) {
                            firstAttendeeWaitReported = true;
                            log.info(`[zoom-sdk] nobody else has joined yet (count=${effectiveCount}) — waiting up to ${Math.round(firstAttendee.remainingMs() / 1000)} s more for the first attendee`);
                        }
                    } else if (consecutiveLonely >= POLLS_BEFORE_LONELY) {
                        log.info(`[zoom-sdk] alone in meeting (count=${effectiveCount}) — leaving`);
                        details.start = false;
                        this.requestEnd({ reason: 'alone-in-meeting', trigger: 'sdk-participants' });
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
        details.start = false;

        await this.leaveMeeting(page);
        try {
            await this.server?.close();
        } catch { /* noop */ }

        log.info(`Meeting ended (reason=${exitInfo.reason} trigger=${exitInfo.trigger ?? 'n/a'}).`);
        return exitInfo;
    }
}
