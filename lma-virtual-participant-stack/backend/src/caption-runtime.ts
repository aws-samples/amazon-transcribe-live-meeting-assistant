/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Wires a platform's caption reader (caption-reader.ts) to its two consumers,
 * the voice naming in caption-naming.ts and the spoken consent replies in
 * consent-captions.ts, for the Google Meet and Teams browser handlers.
 *
 * The handler calls `startCaptionEvidence` once the VP is admitted, before it
 * posts anything in the chat. When either consumer is wanted -- the Virtual
 * Participant section's captionSpeakerNames setting (CAPTION_SPEAKER_NAMES), or
 * a meeting consent flow that reads spoken replies from the captions (the
 * Meeting Consent section's readCaptionReplies) -- that turns the captions on,
 * hidden from the picture, and registers the consumers wanted.
 *
 * The consent consumer accepts lines while the consent flow wants them
 * (MeetingConsentFlow.wantsCaptionReplies), before consent too, and hands on
 * only the replies it finds in them; see consent-captions.ts.
 *
 * The naming consumer accepts lines only while the meeting is being transcribed
 * (consent given where the meeting asks for it, not paused from chat) and voice
 * separation is on for the meeting, since without voice labels there is nothing
 * for a line to name. Until then the page's captions are not read at all. Each
 * accepted line goes into the meeting's caption log on the transcription audio
 * clock, under the roster's spelling of the speaker's name; the log is emptied
 * whenever the consumer stops accepting. While it accepts, the meeting record's
 * speaker names are read every 30 s, so a voice somebody named on the meeting
 * page is left as they named it.
 */
import type { Page } from 'playwright-core';
import type { CaptionPlatform, CaptionTurnOn } from './caption-platforms.js';
import { CaptionReader, setMeetingCaptionReader } from './caption-reader.js';
import { alignCaptionName, captionSpeakerNamesSetting, meetingCaptions, noteSpeakerIdentities } from './caption-naming.js';
import { CaptionReplyFlow, captionReplyListener } from './consent-captions.js';
import { details } from './details.js';
import { kinesisStreamManager } from './kinesis-stream.js';
import { createLogger } from './logger.js';
import { transcriptionService } from './scribe.js';

const log = createLogger('caption-runtime');

const SPEAKER_NAMES_REFRESH_MS = 30_000;

/** Whether a caption speaker is the VP itself. */
const ownNameTest = (ownNames: readonly string[]) => {
    const own = new Set(ownNames.map((n) => n.trim().toLowerCase()).filter(Boolean));
    return (name: string): boolean => {
        const folded = name.trim().toLowerCase();
        return folded === 'you' || own.has(folded);
    };
};

/**
 * Starts reading the captions for speaker naming, when the setting is on.
 * Resolves once the first attempt to turn them on has ended (a few seconds at
 * most); null when the setting is off.
 */
export async function startCaptionEvidence(
    page: Page,
    platform: CaptionPlatform,
    options: {
        ownNames: readonly string[];
        exclusive?: <T>(work: () => Promise<T>) => Promise<T>;
        /** The meeting's consent flow, which may read spoken replies from the captions. */
        consent?: CaptionReplyFlow & { readonly usesCaptions: boolean };
    } = {
        ownNames: [details.scribeIdentity, details.scribeName],
    },
): Promise<{ reader: CaptionReader; result: CaptionTurnOn } | null> {
    const naming = captionSpeakerNamesSetting();
    const consent = options.consent?.usesCaptions ? options.consent : null;
    if (!naming && !consent) {
        log.info(
            '[captions] caption speaker names are off in the configuration and consent replies are not read from captions; captions are not turned on',
        );
        return null;
    }
    const reader = new CaptionReader(platform, { isOwnName: ownNameTest(options.ownNames), exclusive: options.exclusive });
    setMeetingCaptionReader(reader);
    if (consent) {
        reader.addListener(
            captionReplyListener(consent, (key, words, speaker) => reader.shootLine(key, words, speaker), {
                alignName: (name) => alignCaptionName(name, transcriptionService.knownParticipantNames()),
            }),
        );
        consent.setCaptionsOn?.(() => reader.state === 'on');
        log.info('[captions] spoken consent replies are read from the captions too');
    }
    if (!naming) {
        log.info('[captions] caption speaker names are off in the configuration; the captions are read for consent replies only');
        return { reader, result: await reader.start(page) };
    }
    let wasAccepting = false;
    let lastRefresh = 0;
    let refreshing = false;
    const refreshSpeakerNames = (): void => {
        if (refreshing || Date.now() - lastRefresh < SPEAKER_NAMES_REFRESH_MS) return;
        const participantId = details.invite.virtualParticipantId;
        const callId = kinesisStreamManager.getCallId();
        if (!participantId || !callId) return;
        refreshing = true;
        lastRefresh = Date.now();
        void import('./status-manager.js')
            .then(({ createStatusManager }) => createStatusManager(participantId).getSpeakerIdentities(callId))
            .then((raw) => {
                if (raw !== null) noteSpeakerIdentities(raw);
            })
            .catch(() => undefined)
            .finally(() => {
                refreshing = false;
            });
    };
    reader.addListener({
        accepting: () => {
            const accepting = transcriptionService.transcribingLive && transcriptionService.voiceSeparationOn;
            if (!accepting && wasAccepting) meetingCaptions.clear();
            wasAccepting = accepting;
            if (accepting) {
                refreshSpeakerNames();
                // Lines older than the log keeps are dropped every second, not only
                // when a new caption arrives.
                meetingCaptions.prune(transcriptionService.captionClockSeconds());
            }
            return accepting;
        },
        onLine: (line) => {
            meetingCaptions.note(
                line.key,
                alignCaptionName(line.speakerName, transcriptionService.knownParticipantNames()),
                line.text,
                transcriptionService.captionClockSeconds(),
            );
        },
    });
    const result = await reader.start(page);
    return { reader, result };
}
