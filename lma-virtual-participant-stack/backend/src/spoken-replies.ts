/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Final utterances heard in the meeting, for the meeting consent flow to read
 * as spoken consent replies and objections (meeting-consent.ts).
 *
 * Two sources report here: the transcription service, for every final
 * participant result while the meeting is captured, and the consent listener
 * (consent-listener.ts), for what it hears while consent is awaited. Neither
 * reports the voice assistant's own audio.
 *
 * Dependency-free, like consent-roster.ts's sightings, so the transcription
 * service can report without importing the consent flow.
 */

/** A transcript line as the meeting stores it. */
export interface UtteranceLine {
    segmentId: string;
    channel: string;
    /** The speaker as stored: the attendee's name, with the engine's voice label when it has one. */
    speaker: string;
}

export interface SpokenUtterance {
    /** The participant the VP attributes the audio to, or null when it cannot name one. */
    speaker: string | null;
    /**
     * The final text of the utterance. Not logged by anything that receives
     * it, except at DEBUG when it is close to a reply that was not read as one
     * (MeetingConsentFlow.handleSpeech, isSpokenReplyCandidate).
     */
    text: string;
    /**
     * The transcript line the utterance is written as, when it is one: only
     * the transcription service's results while the meeting is captured, and
     * only when the whole utterance is one line's speaker (see
     * singleSpeakerLine). A reply read from it is linked to that line's speaker.
     * Absent for what the consent listener hears, which is never written.
     */
    line?: UtteranceLine;
}

/**
 * The line an utterance written as `lines` is linked by: the first of them,
 * when every one is on the same channel under the same stored speaker. None
 * when there are no lines, or when the utterance was split between speakers,
 * since nothing then says which of them gave a reply read from the whole.
 */
export function singleSpeakerLine(lines: readonly UtteranceLine[]): UtteranceLine | undefined {
    const [first] = lines;
    if (!first || !first.segmentId || !first.speaker.trim()) return undefined;
    const same = lines.every((line) => line.channel === first.channel && line.speaker.trim() === first.speaker.trim());
    return same ? first : undefined;
}

const VOICE_ID_SUFFIX = /\s*\(spk_\d+\)$/;

/**
 * The participant a spoken reply written as `line` is attributed to: the
 * line's speaker as stored, without the speech engine's voice id. That is the
 * name the transcript row was given (speaker-fusion.ts), so the consent record
 * cannot name somebody other than the row it was read from. Null with no
 * line: the reply is then unattributed, as one whose speaker the VP cannot
 * tell. A placeholder such as "Unknown" is passed on as it is; the consent
 * flow treats it as nobody (ConsentRoster.isOwn), as it does any speaker.
 */
export function spokenReplySpeaker(line: UtteranceLine | undefined): string | null {
    const name = (line?.speaker ?? '').trim().replace(VOICE_ID_SUFFIX, '').trim();
    return name.length > 0 ? name : null;
}

/**
 * The participant a spoken reply written as `lines` is attributed to, and the
 * line it is linked by.
 *
 * Written as one speaker's lines, it is that speaker's, linked to the first
 * line (singleSpeakerLine, spokenReplySpeaker), whatever named the row: the
 * fusion already names a short row after the participant the platform held
 * steadily over it (SpeakerFusion.heldSteadily), and captions or an enrolled
 * voice name it otherwise, so the record never disagrees with the row. Written
 * under several names, it is the participant the platform held steadily
 * (`heldSteadily`) when one of the rows is named after them. Written as lines of one name,
 * some with the voice id and some without, it is that name's, unlinked.
 * Written under several names --
 * on Amazon Transcribe the rows of one result are cut where the platform's
 * active speaker changes, whether or not voice separation is on -- it is
 * attributed to `shownMost`, the participant the platform showed for most of
 * the result, when one of its rows is named after them, and linked to none:
 * the consent record then still names a person the transcript gives the reply
 * to. When no row is named after `shownMost` (rows named by proven voices the
 * platform contradicts), it is attributed to nobody. With no lines at all (a
 * result that could not be built into rows, so none is written), it is
 * `shownMost`'s, unlinked, as every Amazon Transcribe reply was before rows
 * were read: no row can disagree. The caller passes as `shownMost` what it
 * passed before: the participant shown for most of the result, or before
 * anybody was shown, the participant last reported.
 */
export function spokenReplyAttribution(
    lines: readonly UtteranceLine[],
    shownMost: string | null | undefined,
    heldSteadily?: string | null,
): { speaker: string | null; line?: UtteranceLine } {
    const line = singleSpeakerLine(lines);
    const steady = (heldSteadily ?? '').trim();
    // One speaker's lines: that row's name, whatever named it (the voice, a
    // steady page, captions, an enrolled voice), so the record and the
    // transcript always agree.
    if (line) return { speaker: spokenReplySpeaker(line), line };
    const shown = (shownMost ?? '').trim();
    if (lines.length === 0) return { speaker: steady || shown || null };
    // Rows under several names: the participant the page held steadily, when
    // one of the rows is named after them (the fusion named it by that rule).
    if (steady && lines.some((each) => spokenReplySpeaker(each) === steady)) return { speaker: steady };
    // Rows under one name, some with the voice id and some without: that name's.
    const names = new Set(lines.map((each) => spokenReplySpeaker(each)));
    if (names.size === 1) {
        const [only] = names;
        if (only) return { speaker: only };
    }
    if (shown && lines.some((each) => spokenReplySpeaker(each) === shown)) return { speaker: shown };
    return { speaker: null };
}

type SpokenUtteranceListener = (utterance: SpokenUtterance) => void;

const listeners = new Set<SpokenUtteranceListener>();

export function noteSpokenUtterance(utterance: SpokenUtterance): void {
    if (!utterance.text || !utterance.text.trim()) return;
    for (const listener of listeners) {
        try {
            listener(utterance);
        } catch {
            /* a listener must never break transcription */
        }
    }
}

export function onSpokenUtterance(listener: SpokenUtteranceListener): () => void {
    listeners.add(listener);
    return () => listeners.delete(listener);
}
